"""Presenter-script mode: parsing a talk track, pinning its cues to steps, and
carrying its opening / wrap-up through to the cards — narration kept verbatim."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from demo_narrator.demo import script as script_mod
from demo_narrator.demo.build import card_narrations
from demo_narrator.demo.flow import load_flow, merge_flows
from demo_narrator.demo.generate import _build_prompt, _place_cue, dedupe_steps
from demo_narrator.demo.models import Beat, FlowSpec, Locator, Step
from demo_narrator.demo.profile import ProjectProfile
from demo_narrator.demo.script import clean_narration, parse_script
from demo_narrator.errors import FlowError

_SCRIPT = """\
# Bringing A4 and A5 in

## 1. Opening

Hi everyone, thanks for joining.
Please allow me to share my screen.

This sprint we focused on **A4 and A5**.

---

## 2. Object from library — product tile *(#6 – 97481)*

*[Open the add object from library search and search for "Matrix".]*

Let's start in the library search.

The label now says **A1-A5** instead of A1-A3.

*[Hover over the question-mark icon.]* When I hover, the cursor shows it's clickable.

## 3. Copy & paste an object *(#14 – 96636)*

Finally, copy and paste.

*[Copy the object "composite demo" to the same section]*

In the copy:
- Every object's **A4 and A5 values** came across.

## 4. Wrap-up

So that's A4 and A5.

Thanks to the team.
"""


def test_parse_splits_opening_sections_and_wrap_up() -> None:
    s = parse_script(_SCRIPT)
    assert s.title == "Bringing A4 and A5 in"
    assert s.intro == (
        "Hi everyone, thanks for joining. Please allow me to share my screen. "
        "This sprint we focused on A4 and A5."
    )
    assert s.outro == "So that's A4 and A5. Thanks to the team."
    assert [(x.number, x.task, x.title) for x in s.sections] == [
        (2, 97481, "Object from library — product tile"),
        (3, 96636, "Copy & paste an object"),
    ]


def test_parse_keeps_directions_and_cues_in_order() -> None:
    sec = parse_script(_SCRIPT).sections[0]
    assert [(i.kind, i.text) for i in sec.items] == [
        ("do", 'Open the add object from library search and search for "Matrix".'),
        ("say", "Let's start in the library search."),
        ("say", "The label now says A1-A5 instead of A1-A3."),
        ("do", "Hover over the question-mark icon."),          # inline direction
        ("say", "When I hover, the cursor shows it's clickable."),
    ]
    # a list joins its lead-in line into one spoken cue
    assert parse_script(_SCRIPT).sections[1].cues[-1] == (
        "In the copy: Every object's A4 and A5 values came across."
    )


def test_prompt_text_numbers_the_cues() -> None:
    text = parse_script(_SCRIPT).sections[0].prompt_text()
    assert "[DO] Hover over the question-mark icon." in text
    assert '[CUE 1] "Let\'s start in the library search."' in text
    assert "[CUE 3]" in text and "[CUE 4]" not in text


def test_narration_only_middle_section_carries_into_the_next() -> None:
    s = parse_script(
        "## A\n*[do a]*\nOne.\n\n## Aside\nJust talking.\n\n## B\n*[do b]*\nTwo.\n"
    )
    assert [x.title for x in s.sections] == ["A", "B"]
    assert s.sections[1].cues == ["Just talking.", "Two."]
    assert s.intro is None and s.outro is None


def test_parse_rejects_scripts_with_nothing_to_show() -> None:
    with pytest.raises(FlowError, match="no '## ' sections"):
        parse_script("Just a paragraph.")
    with pytest.raises(FlowError, match="no stage directions"):
        parse_script("## Intro\nHello.\n## Outro\nBye.\n")


def test_clean_narration_strips_markdown_but_not_symbols() -> None:
    assert clean_narration('This **"+2"** and *one* `code`  row') == 'This "+2" and one code row'
    assert clean_narration("2 * 3 = 6") == "2 * 3 = 6"


def test_place_cue_attaches_the_next_cue_and_catches_up_skipped_ones() -> None:
    cues = ["One.", "Two.", "Three."]
    st = Step(action="dwell")
    assert _place_cue(st, 1, cues, 0) == 1 and st.say == "One."
    jump = Step(action="dwell")
    assert _place_cue(jump, 3, cues, 1) == 3 and jump.say == "Two. Three."
    for stale in (None, 1, 4, True, "2"):
        quiet = Step(action="dwell")
        assert _place_cue(quiet, stale, cues, 1) == 1 and quiet.say is None


def test_dedupe_keeps_narration_of_a_dropped_repeat_and_never_merges_dwells() -> None:
    click = Locator(role="button", name="Gear")
    steps = [
        Step(action="click", locator=click, say="Open it."),
        Step(action="click", locator=click, say="Columns."),
        Step(action="dwell", say="First."),
        Step(action="dwell", say="Second."),
    ]
    out = dedupe_steps(steps)
    assert [s.say for s in out] == ["Open it. Columns.", "First.", "Second."]


def test_script_prompt_locks_narration() -> None:
    prof = ProjectProfile(name="app", base_url="http://x")
    prompt = _build_prompt(
        "TASK", prof, "http://x/", [Step(action="dwell", say="One.")], "els", 20, None,
        hint="## S\n[CUE 1] \"One.\"\n[CUE 2] \"Two.\"", cues=["One.", "Two."], placed=1,
    )
    assert "PRESENTER SCRIPT" in prompt
    assert 'NEXT CUE TO PLACE: 2 — "Two."' in prompt
    assert "NEVER write `say`" in prompt
    assert "~8-12 narrated steps" not in prompt
    free = _build_prompt("TASK", prof, "http://x/", [], "els", 12, None, hint="do x")
    assert "PRESENTER SCRIPT" not in free and "OPERATOR GUIDANCE" in free


def _flow(**kw: Any) -> FlowSpec:
    beats = kw.pop("beats", [Beat(title="A", steps=[Step(action="dwell", say="x")])])
    return FlowSpec(name="f", project="p", beats=beats, **kw)


def test_card_narrations_prefer_the_scripts_own_lines() -> None:
    default = card_narrations(_flow(), None, ["A"])
    assert default[0].startswith("Here's the") and default[1] == ["First up: A."]
    scripted = _flow(
        intro_say="Hi all.", outro_say="Thanks.",
        beats=[Beat(title="A", card_say="", steps=[Step(action="dwell")])],
    )
    assert card_narrations(scripted, None, ["A"]) == ("Hi all.", [""], "Thanks.")


def test_merge_takes_intro_from_the_first_and_outro_from_the_last() -> None:
    a = _flow(intro_say="Hi.", outro_say="ignored")
    b = _flow(outro_say="Bye.")
    merged = merge_flows([a, b], name="m", title="M")
    assert (merged.intro_say, merged.outro_say) == ("Hi.", "Bye.")
    assert merge_flows([_flow(), _flow()], name="m", title="M").intro_say is None


def test_generate_script_flow_saves_each_section_and_reuses_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_generate(profile: Any, task_id: int, task_text: str, backend: Any, **kw: Any) -> FlowSpec:
        calls.append({"task": task_id, **kw})
        steps = [Step(action="goto", path="/")] + [Step(action="dwell", say=c) for c in kw["cues"]]
        return FlowSpec(name="g", project="app", locale="en", beats=[Beat(task=task_id, steps=steps)])

    monkeypatch.setattr(script_mod, "generate_flow", fake_generate)
    monkeypatch.setattr(script_mod, "fetch_task", lambda p, t: (_ for _ in ()).throw(RuntimeError("no PAT")))
    prof = ProjectProfile(name="app", base_url="http://x")
    parsed = parse_script(_SCRIPT)
    flows = tmp_path / "flows"

    flow, target = script_mod.generate_script_flow(
        prof, parsed, backend=None, storage_state=None, name="a4a5",  # type: ignore[arg-type]
        flows_dir=flows, profiles_dir=tmp_path,
    )
    assert target == flows / "a4a5.demoflow.yaml"
    assert (flows / "a4a5" / "section-02.demoflow.yaml").exists()
    saved = load_flow(target)
    assert saved.intro_say == parsed.intro and saved.outro_say == parsed.outro
    assert [b.title for b in saved.beats] == [s.title for s in parsed.sections]
    assert all(b.card_say == "" for b in saved.beats)
    assert [b.task for b in saved.beats] == [97481, 96636]
    # every cue survives verbatim, in order
    assert [s.say for s in saved.beats[1].steps if s.say] == parsed.sections[1].cues
    # the second section is told it starts from scratch, after what the first did
    assert "STARTING POINT" in calls[1]["hint"] and "STARTING POINT" not in calls[0]["hint"]

    calls.clear()
    script_mod.generate_script_flow(
        prof, parsed, backend=None, storage_state=None, name="a4a5",  # type: ignore[arg-type]
        flows_dir=flows, profiles_dir=tmp_path, only={3},
    )
    assert [c["task"] for c in calls] == [96636]  # section 2 reused from disk

    with pytest.raises(FlowError, match="has not been generated yet"):
        script_mod.generate_script_flow(
            prof, parsed, backend=None, storage_state=None, name="fresh",  # type: ignore[arg-type]
            flows_dir=flows, profiles_dir=tmp_path, only={3},
        )


def test_opening_load_is_trimmed_only_for_a_beat_that_opens_with_goto() -> None:
    from demo_narrator.demo.build import opening_load_sec
    from demo_narrator.demo.runner import StepTiming

    def beat(*steps: Step) -> FlowSpec:
        return _flow(beats=[Beat(steps=list(steps))])

    timings = [StepTiming(0, "goto", None, None, 31.0, 0.0), StepTiming(1, "click", None, None, 33.0, 0.0)]
    opens = beat(Step(action="goto", path="/x"), Step(action="dwell"))
    assert opening_load_sec(opens, timings) == pytest.approx(30.5)
    clicks = beat(Step(action="dwell"), Step(action="goto", path="/x"))
    assert opening_load_sec(clicks, timings) == 0.0
    assert opening_load_sec(opens, []) == 0.0


def test_parallel_sections_isolate_a_failure_and_keep_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from demo_narrator.errors import ScriptGenerationError

    def fake_generate(profile: Any, task_id: int, task_text: str, backend: Any, **kw: Any) -> FlowSpec:
        if task_id == 96636:
            raise RuntimeError("Page.goto: Timeout 10000ms exceeded.")
        steps = [Step(action="dwell", say=c) for c in kw["cues"]]
        return FlowSpec(name="g", project="app", locale="en", beats=[Beat(task=task_id, steps=steps)])

    monkeypatch.setattr(script_mod, "generate_flow", fake_generate)
    monkeypatch.setattr(script_mod, "fetch_task", lambda p, t: f"## {t}")
    prof = ProjectProfile(name="app", base_url="http://x")
    flows = tmp_path / "flows"
    with pytest.raises(ScriptGenerationError, match=r"1 of 2 section\(s\) failed .*sections 3"):
        script_mod.generate_script_flow(
            prof, parse_script(_SCRIPT), backend=None, storage_state=None,  # type: ignore[arg-type]
            name="p", flows_dir=flows, profiles_dir=tmp_path, parallel=4,
        )
    assert (flows / "p" / "section-02.demoflow.yaml").exists()   # the good one is kept
    assert not (flows / "p.demoflow.yaml").exists()              # no half-combined flow


def test_resume_generates_only_the_sections_not_saved_yet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def fake_generate(profile: Any, task_id: int, task_text: str, backend: Any, **kw: Any) -> FlowSpec:
        calls.append(task_id)
        return FlowSpec(name="g", project="app", locale="en",
                        beats=[Beat(task=task_id, steps=[Step(action="dwell", say=c) for c in kw["cues"]])])

    monkeypatch.setattr(script_mod, "generate_flow", fake_generate)
    monkeypatch.setattr(script_mod, "fetch_task", lambda p, t: f"## {t}")
    prof = ProjectProfile(name="app", base_url="http://x")
    parsed = parse_script(_SCRIPT)
    flows = tmp_path / "flows"
    kw: dict[str, Any] = {"backend": None, "storage_state": None, "name": "r",
                          "flows_dir": flows, "profiles_dir": tmp_path, "parallel": 1}
    real = fake_generate
    monkeypatch.setattr(script_mod, "generate_flow", lambda *a, **k: (
        (_ for _ in ()).throw(RuntimeError("You've hit your session limit")) if a[1] == 96636 else real(*a, **k)))
    with pytest.raises(Exception, match="1 of 2 section"):
        script_mod.generate_script_flow(prof, parsed, **{**kw, "parallel": 2})  # cut short after §2
    monkeypatch.setattr(script_mod, "generate_flow", fake_generate)
    calls.clear()
    flow, _ = script_mod.generate_script_flow(prof, parsed, resume=True, **kw)
    assert calls == [96636]                       # only the missing section ran
    assert [b.task for b in flow.beats] == [97481, 96636]
