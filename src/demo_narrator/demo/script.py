"""Presenter scripts: a markdown talk track turned into a narrated demo flow.

A script is what the presenter wants said, word for word, with the on-screen
actions written in between as stage directions in italic brackets:

    ## 2. Object from library — product tile *(#6 – 97481)*

    *[Open the add object from library search and search for "Matrix".]*

    Let's start in the library search, where users find products.

Each ``##`` section becomes one beat (one feature). Its stage directions tell the
generator what to do; its narration paragraphs become *cues* that the generator
pins to the step each belongs after — spoken verbatim, never rewritten. Sections
without any stage directions at the very start or end of the script are the
opening and the wrap-up, spoken over the intro and outro cards.
"""

from __future__ import annotations

import concurrent.futures
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from ..errors import FlowError, ScriptGenerationError
from ..progress import ProgressFn, report
from .decision import DecisionBackend
from .flow import load_flow, merge_flows, save_flow
from .generate import dedupe_steps, fetch_task, generate_flow, resolve_hint
from .models import FlowSpec
from .profile import ProjectProfile

logger = logging.getLogger(__name__)

# "## 2. Title *(#6 – 97481)*" -> number 2, title, task 97481 (the last long number
# in the trailing parenthetical; "#6" there is the presenter's own item number).
_HEADING = re.compile(r"^##\s+(?:(\d+)[.)]\s+)?(.+?)\s*$")
_TRAILER = re.compile(r"\s*\*{0,2}_?\(([^()]*)\)_?\*{0,2}\s*$")
_TASK_ID = re.compile(r"\b(\d{4,})\b")
# a stage direction: *[...]* or _[...]_ anywhere, or a paragraph that is just [...]
_DIRECTION = re.compile(r"[*_]\[(.+?)\][*_]", re.S)
_BARE_DIRECTION = re.compile(r"^\[(.+)\]$", re.S)
_RULE = re.compile(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


@dataclass
class ScriptItem:
    kind: Literal["do", "say"]
    text: str


@dataclass
class ScriptSection:
    title: str
    number: int | None = None
    task: int | None = None
    items: list[ScriptItem] = field(default_factory=list)

    @property
    def cues(self) -> list[str]:
        return [i.text for i in self.items if i.kind == "say"]

    @property
    def directions(self) -> list[str]:
        return [i.text for i in self.items if i.kind == "do"]

    @property
    def key(self) -> str:
        """Stable file stem for this section's own flow."""
        if self.number is not None:
            return f"section-{self.number:02d}"
        slug = re.sub(r"[^a-z0-9]+", "-", self.title.lower()).strip("-")[:40]
        return f"section-{slug or 'untitled'}"

    def prompt_text(self) -> str:
        """The section as the generator reads it: [DO] directions, numbered [CUE n]s."""
        lines = [f"## {self.title}"]
        n = 0
        for item in self.items:
            if item.kind == "do":
                lines.append(f"[DO] {item.text}")
            else:
                n += 1
                lines.append(f'[CUE {n}] "{item.text}"')
        return "\n".join(lines)


@dataclass
class Script:
    title: str
    sections: list[ScriptSection]   # the demo sections, one beat each
    intro: str | None = None        # opening, spoken over the intro card
    outro: str | None = None        # wrap-up, spoken over the outro card


def clean_narration(text: str) -> str:
    """Markdown to speakable text: drop emphasis/code marks, collapse whitespace."""
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", text)
    text = re.sub(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)", r"\1", text)
    return " ".join(text.split())


def _paragraphs(lines: list[str]) -> list[str]:
    paras: list[str] = []
    buf: list[str] = []
    for line in [*lines, ""]:
        if not line.strip() or _RULE.match(line):
            if buf:
                paras.append(" ".join(buf))
                buf = []
            continue
        buf.append(_BULLET.sub("", line.strip()))
    return paras


def _items(lines: list[str]) -> list[ScriptItem]:
    items: list[ScriptItem] = []

    def say(text: str) -> None:
        text = clean_narration(text)
        if text:
            items.append(ScriptItem("say", text))

    for para in _paragraphs(lines):
        bare = _BARE_DIRECTION.match(para)
        if bare:
            items.append(ScriptItem("do", " ".join(bare.group(1).split())))
            continue
        pos = 0
        for m in _DIRECTION.finditer(para):
            say(para[pos:m.start()])
            items.append(ScriptItem("do", " ".join(m.group(1).split())))
            pos = m.end()
        say(para[pos:])
    return items


def _heading(line: str) -> tuple[int | None, str, int | None]:
    m = _HEADING.match(line)
    assert m is not None
    number = int(m.group(1)) if m.group(1) else None
    title, task = m.group(2), None
    trailer = _TRAILER.search(title)
    if trailer:
        ids = _TASK_ID.findall(trailer.group(1))
        if ids:
            task = int(ids[-1])
            title = title[: trailer.start()]
    return number, clean_narration(title).rstrip(" —-:"), task


def parse_script(text: str, *, default_title: str = "Demo") -> Script:
    """Parse a presenter script (see the module docstring for the format)."""
    title = default_title
    raw: list[tuple[str, list[str]]] = []  # (heading line, body lines)
    for line in text.splitlines():
        if line.startswith("# ") and not raw:
            title = clean_narration(line[2:]) or default_title
        elif _HEADING.match(line):
            raw.append((line, []))
        elif raw:
            raw[-1][1].append(line)
    if not raw:
        raise FlowError("The script has no '## ' sections — one section per demo part.")

    sections = []
    for heading, body in raw:
        number, sec_title, task = _heading(heading)
        sections.append(ScriptSection(sec_title, number, task, _items(body)))

    def narration_only(sec: ScriptSection) -> bool:
        return not sec.directions

    intro_parts: list[str] = []
    while sections and narration_only(sections[0]):
        intro_parts += sections.pop(0).cues
    outro_parts: list[str] = []
    while sections and narration_only(sections[-1]):
        outro_parts = sections.pop().cues + outro_parts
    if not sections:
        raise FlowError(
            "The script has no stage directions (*[...]*) — nothing to show on screen."
        )
    # a narration-only section in the middle is spoken at the start of the next one
    demo: list[ScriptSection] = []
    carry: list[ScriptItem] = []
    for sec in sections:
        if narration_only(sec):
            carry += sec.items
            continue
        sec.items = carry + sec.items
        carry = []
        demo.append(sec)
    return Script(
        title=title,
        sections=demo,
        intro=" ".join(intro_parts) or None,
        outro=" ".join(outro_parts) or None,
    )


def load_script(path: Path) -> Script:
    if not path.exists():
        raise FlowError(f"Script not found: {path}")
    stem = path.stem.replace("-", " ").replace("_", " ").strip().title()
    return parse_script(path.read_text(encoding="utf-8"), default_title=stem or "Demo")


def _lead_in(previous: ScriptSection | None) -> str:
    if previous is None:
        return ""
    done = "\n".join(f"  - {d}" for d in previous.directions)
    return (
        "\n\nSTARTING POINT: this part is recorded ON ITS OWN, starting from the app's home "
        "page — nothing from the previous part carries over. The previous part "
        f'("{previous.title}") did:\n{done}\n'
        "If the first [DO] below assumes the screen the previous part ended on, get back "
        "there first with set-up steps that carry no cue."
    )


def _section_steps(sec: ScriptSection, max_steps: int | None) -> int:
    """Turn budget: room for the set-up navigation plus every direction and cue."""
    if max_steps is not None:
        return max_steps
    # live apps cost turns (slow loads, a retried locator): ~5 per direction holds up
    return min(50, 12 + 5 * len(sec.directions) + len(sec.cues))


DEFAULT_PARALLEL = 4  # sections generated at once; each is its own browser + model loop


def _generate_section(
    profile: ProjectProfile, script: Script, i: int, backend: DecisionBackend, *,
    storage_state: str | None, name: str, part_path: Path, profiles_dir: Path,
    max_steps: int | None, headless: bool, on_progress: ProgressFn | None,
) -> FlowSpec:
    """Generate and save one section's own flow (a single beat)."""
    sec = script.sections[i]
    label = f"section {sec.number}" if sec.number is not None else f'"{sec.title}"'
    report(on_progress, "generate", f"{label} ({i + 1}/{len(script.sections)}): {sec.title}")
    task_text = f"## {sec.title}"
    if sec.task is not None:
        try:
            task_text = fetch_task(profile, sec.task)
        except Exception as exc:  # noqa: BLE001 - the script itself is the spec
            logger.warning("could not fetch work item %s (%s); using the script alone",
                           sec.task, str(exc).splitlines()[0])
    extra = resolve_hint(profile.name, sec.task, None, profiles_dir) if sec.task else None
    guidance = sec.prompt_text() + _lead_in(script.sections[i - 1] if i else None)
    if extra:
        guidance += f"\n\nTECHNICAL NOTES from the feature's developer (locators, data):\n{extra}"

    f = generate_flow(
        profile, sec.task or 0, task_text, backend,
        storage_state=storage_state, max_steps=_section_steps(sec, max_steps),
        headless=headless, hint=guidance, on_progress=on_progress, cues=sec.cues,
    )
    beat = f.beats[0]
    beat.steps = dedupe_steps(beat.steps)
    beat.title = sec.title
    beat.task = sec.task
    beat.card_say = ""  # the script introduces each part itself
    part = FlowSpec(
        version=1, name=f"{name}-{sec.key}", title=sec.title, project=profile.name,
        locale=f.locale, beats=[beat],
    )
    save_flow(part, part_path)
    report(on_progress, "generate", f"{label} done: {len(beat.steps)} steps")
    return part


def generate_script_flow(
    profile: ProjectProfile,
    script: Script,
    backend: DecisionBackend,
    *,
    storage_state: str | None,
    name: str,
    flows_dir: Path,
    profiles_dir: Path,
    only: set[int] | None = None,
    max_steps: int | None = None,
    headless: bool = True,
    parallel: int = DEFAULT_PARALLEL,
    resume: bool = False,
    on_progress: ProgressFn | None = None,
) -> tuple[FlowSpec, Path]:
    """Generate one beat per script section and save the combined flow.

    Sections are independent (each is recorded on its own, from the home page),
    so up to ``parallel`` of them are generated at once, each in its own browser.
    Each section's flow is saved under ``flows_dir/<name>/`` as soon as it is
    done, so a run that fails part-way keeps what finished, and ``only``
    (section numbers) regenerates just those sections while reusing the rest.
    ``resume`` skips every section whose flow is already saved — how a run cut
    short (a usage limit, one failed section) is finished without redoing work.
    Narration is the script's, verbatim: it is never polished.
    """
    part_dir = flows_dir / name
    paths = [part_dir / f"{sec.key}.demoflow.yaml" for sec in script.sections]
    todo = [
        i for i, sec in enumerate(script.sections)
        if (only is None or (sec.number is not None and sec.number in only))
        and not (resume and paths[i].exists())
    ]
    if resume and len(todo) < len(script.sections):
        report(on_progress, "generate",
               f"resuming: {len(script.sections) - len(todo)} section(s) already saved, {len(todo)} to go")
    for i, sec in enumerate(script.sections):
        if i not in todo and not paths[i].exists():
            raise FlowError(
                f'Section {sec.number} ("{sec.title}") has not been generated yet — '
                "include it in the sections to generate."
            )

    parts: dict[int, FlowSpec] = {}
    failed: dict[int, str] = {}

    def run(i: int) -> FlowSpec:
        return _generate_section(
            profile, script, i, backend, storage_state=storage_state, name=name,
            part_path=paths[i], profiles_dir=profiles_dir, max_steps=max_steps,
            headless=headless, on_progress=on_progress,
        )

    workers = max(1, min(parallel, len(todo) or 1))
    if workers == 1:
        for i in todo:
            parts[i] = run(i)
    else:
        # sync Playwright is per-thread: every section gets its own playwright + browser
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(run, i): i for i in todo}
            for fut in concurrent.futures.as_completed(futures):
                i = futures[fut]
                try:
                    parts[i] = fut.result()
                except Exception as exc:  # noqa: BLE001 - one section must not sink the rest
                    failed[i] = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                    logger.warning("section %s failed: %s", script.sections[i].number, failed[i])
    if failed:
        nums = ", ".join(str(script.sections[i].number or script.sections[i].title) for i in sorted(failed))
        detail = "; ".join(f"{script.sections[i].number}: {msg}" for i, msg in sorted(failed.items()))
        raise ScriptGenerationError(
            f"{len(failed)} of {len(todo)} section(s) failed ({detail}). The others are saved — "
            f"regenerate just these: sections {nums}."
        )
    for i in range(len(script.sections)):
        if i not in parts:
            parts[i] = load_flow(paths[i])

    if not parts:
        raise ScriptGenerationError("The script produced no sections to generate.")
    flow = merge_flows([parts[i] for i in sorted(parts)], name=name, title=script.title)
    flow.intro_say = script.intro
    flow.outro_say = script.outro
    target = flows_dir / f"{name}.demoflow.yaml"
    save_flow(flow, target)
    return flow, target
