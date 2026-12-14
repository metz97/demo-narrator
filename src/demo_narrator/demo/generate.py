"""Supervised flow generation: Claude proposes one browser action at a time,
we execute it against the logged-in app and feed back the DOM, until the feature
is demonstrated. The result is a reviewable flow spec (Stage B, assisted mode).

Claude never drives the browser directly — the runner executes every action, so
navigation stays deterministic and destructive confirmations can be blocked.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from ..errors import ScriptGenerationError
from ..progress import ProgressFn, report
from ..trackers import tracker_from_profile
from .decision import DecisionBackend
from .frames import (
    PopupWatcher,
    embedded_app_for,
    frame_chains,
    restore_session_storage,
    snapshot_session_storage,
)
from .models import Beat, FlowSpec, Step
from .profile import ProjectProfile
from .runner import _import_playwright, _run_step, ensure_embedded_signed_in, ensure_session, settle

logger = logging.getLogger(__name__)

_DESTRUCTIVE = ("delete", "remove")  # never auto-click these during exploration
_NAV_TIMEOUT_MS = 45000  # page loads during exploration (actions keep 10s)

# One interactive element, as surfaced to Claude with a ready-to-use locator.
# Each element carries its nearest-row `context` text so repeated per-row controls
# (kebab menus, checkboxes) can be told apart.
_CAPTURE_JS = r"""
(testAttr) => {
  function ariaRole(el) {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit;
    const t = el.tagName.toLowerCase();
    if (t === 'a' && el.hasAttribute('href')) return 'link';
    if (t === 'button') return 'button';
    if (t === 'select') return 'combobox';
    if (t === 'textarea') return 'textbox';
    if (t === 'input') {
      const ty = (el.getAttribute('type') || 'text').toLowerCase();
      if (ty === 'checkbox') return 'checkbox';
      if (ty === 'radio') return 'radio';
      if (ty === 'button' || ty === 'submit') return 'button';
      return 'textbox';
    }
    if (t === 'h1' || t === 'h2' || t === 'h3') return 'heading';
    return t;
  }
  function clean(t) { return (t || '').trim().replace(/\s+/g, ' ').slice(0, 50); }
  function rowContext(el) {
    const row = el.closest('tr,[role="row"],li');
    return row ? clean(row.innerText) : '';
  }
  function headerText(el) {
    return clean((el.innerText || '').split('\n')[0]);
  }
  const q = (v) => '"' + String(v).replace(/\\/g, '\\\\').replace(/"/g, '\\"') + '"';
  // Icon-only controls (MUI IconButton, FontAwesome) have no accessible name; the
  // icon identifies them — a kebab is `button:has(svg[data-testid="MoreVertIcon"])`.
  function iconOf(el) {
    const svg = el.querySelector('svg[data-testid],svg[data-icon]');
    // production MUI builds drop the icon's data-testid: still an icon button, just unnamed
    if (!svg) return el.querySelector('svg') ? { name: null, attr: null } : null;
    if (svg.getAttribute('data-testid')) return { name: svg.getAttribute('data-testid'), attr: 'data-testid' };
    return { name: svg.getAttribute('data-icon'), attr: 'data-icon' };
  }
  // Playwright's css/testid locators match hidden elements too, so an `nth` for
  // them must be the element's index among ALL document matches, not among the
  // visible ones listed here — otherwise nth:0 clicks some other, hidden button.
  function domIndex(selector, el) {
    try {
      const all = [...document.querySelectorAll(selector)];
      return [all.indexOf(el), all.length];
    } catch (e) { return [-1, 0]; }
  }
  const sel = 'button,a[href],input,textarea,select,[role="button"],[role="menuitem"],'
    + '[role="checkbox"],[role="tab"],[role="radio"],[role="link"],[role="option"],'
    + '[' + testAttr + '],h1,h2,h3';
  // Section markers: accordion/group headers and headings. A control's "section"
  // is the nearest such marker BEFORE it in document order — this is how a
  // checkbox learns it lives under "Manufacturer" vs "Program operator".
  const sectionSel = 'button[aria-expanded],[' + testAttr + '$="-header"],h1,h2,h3,h4';
  // Detect a REAL open dialog (strict: role=dialog / aria-modal only — MUI uses
  // .MuiModal-root for drawers and menus too, which must NOT hijack the digest).
  const dialogs = [...document.querySelectorAll('[role="dialog"],[aria-modal="true"],.MuiDialog-container')]
    .filter(d => { const r = d.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
  const modal = dialogs.length ? dialogs[dialogs.length - 1] : null;
  // Open popovers / menus (a column picker, a kebab menu) are what the last click
  // opened, yet they render at the END of <body> — after every table row — so the
  // listing budget cut them off. Ranked with dialogs, never used to scope.
  const overlays = [...document.querySelectorAll('.MuiPopover-paper,.MuiPopper-root,[role="menu"],[role="listbox"]')]
    .filter(d => { const r = d.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
  const out = [];
  const seen = new Set();
  let section = '';
  // single pass over candidates AND section markers, in document order
  for (const el of document.querySelectorAll(sel + ',' + sectionSel)) {
    // update the running section (skip result-tile titles — those aren't sections)
    if (el.matches(sectionSel) && el.getAttribute(testAttr) !== 'item-title') {
      const t = headerText(el);
      if (t) section = t;
    }
    if (!el.matches(sel)) continue;
    // an icon <svg> inside a button is the button's picture, not a control
    if (el.closest('svg') && !el.matches('[role]')) continue;
    const rect = el.getBoundingClientRect();
    // visibility:hidden keeps its box (MUI's KebabMenu hides that way), so size alone lies
    const visible = !!(el.offsetParent || rect.width || rect.height) && rect.width > 0 && rect.height > 0
      && (!el.checkVisibility || el.checkVisibility({ visibilityProperty: true }));
    if (!visible) continue;
    const testid = el.getAttribute(testAttr);
    const role = ariaRole(el);
    const name = (el.getAttribute('aria-label') || el.getAttribute('placeholder')
      || (el.innerText || '').trim().split('\n')[0] || el.value || el.getAttribute('title') || '').slice(0, 60);
    const context = rowContext(el) || section;   // row wins (more specific), else section
    const tag = el.tagName.toLowerCase();
    const icon = name ? null : iconOf(el);
    const css = icon && icon.name ? tag + ':has(svg[' + icon.attr + '=' + q(icon.name) + '])' : tag;
    const [cssIdx, cssCount] = domIndex(css, el);
    const [testidIdx, testidCount] = testid ? domIndex('[' + testAttr + '=' + q(testid) + ']', el) : [-1, 0];
    // include context in the dedupe key so identical per-row/section controls stay distinct
    const key = role + '|' + name + '|' + (testid || '') + '|' + context + '|' + (name ? '' : cssIdx);
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({
      tag, role, name, testid, context, icon: icon ? (icon.name || 'unlabelled') : null,
      ariaLabel: el.getAttribute('aria-label'), placeholder: el.getAttribute('placeholder'),
      css, cssIdx, cssCount, testidIdx, testidCount,
      enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true',
      chrome: !!el.closest('header,footer,nav,[role="navigation"]'),
      inModal: !!(modal && modal.contains(el)),
      inOverlay: overlays.some(o => o.contains(el)),
    });
  }
  // Priority order for the element budget: open dialog / popover / menu content,
  // then page content, then header/footer/nav chrome (stable within each tier). Ordering
  // instead of hard scoping means a detection mistake can never blind the digest.
  return out.map((e, i) => [e, i])
    .sort((a, b) => ((b[0].inModal || b[0].inOverlay) - (a[0].inModal || a[0].inOverlay))
      || (a[0].chrome - b[0].chrome) || (a[1] - b[1]))
    .map((p) => p[0]);
}
"""

_NAMED_ROLES = {
    "link", "button", "menuitem", "checkbox", "tab", "radio", "option", "combobox", "heading",
}


def _suggest_locator(e: dict[str, Any]) -> dict[str, Any]:
    """The exact locator Claude should copy for an element (testid > role+name >
    text > icon css), scoped to its iframe when it lives in one."""
    if e.get("testid"):
        loc: dict[str, Any] = {"testid": e["testid"]}
    elif e.get("role") == "textbox" and (e.get("ariaLabel") or e.get("placeholder")):
        # an input's text is never on the page: {"text": ...} can't match it. Its
        # aria-label is its accessible name; else its placeholder identifies it.
        loc = ({"role": "textbox", "name": e["ariaLabel"]} if e.get("ariaLabel")
               else {"placeholder": e["placeholder"]})
    elif e.get("name") and e.get("role") in _NAMED_ROLES:
        loc = {"role": e["role"], "name": e["name"]}
    elif e.get("name"):
        loc = {"text": e["name"]}
    else:
        loc = {"css": e.get("css") or e.get("tag", "*")}
    chain = e.get("frame") or []
    if chain:
        loc["frame"] = chain[0] if len(chain) == 1 else list(chain)
    return loc


def _dom_nth(e: dict[str, Any], loc: dict[str, Any]) -> tuple[bool, int | None]:
    """(known, nth) from the in-page index for testid/css locators. ``known`` is
    False when the capture didn't report one (fall back to the listing count)."""
    for key, idx, count in (("testid", "testidIdx", "testidCount"), ("css", "cssIdx", "cssCount")):
        if key in loc and e.get(count):
            if e[count] > 1 and e.get(idx, -1) >= 0:
                return True, int(e[idx])
            return True, None
    return False, None

_LOCATOR_SCHEMA = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "properties": {
        "testid": {"type": "string"},
        "role": {"type": "string"},
        "name": {"type": "string"},
        "label": {"type": "string"},
        "text": {"type": "string"},
        "placeholder": {"type": "string"},
        "css": {"type": "string"},
        "nth": {"type": "integer"},
        "frame": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
    },
}

_STEP_SCHEMA = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "goto", "click", "fill", "press", "select", "hover",
                "scroll_to", "highlight", "wait_for", "expect", "dwell",
            ],
        },
        "locator": _LOCATOR_SCHEMA,
        "path": {"type": ["string", "null"]},
        "value": {"type": ["string", "null"]},
        "keys": {"type": ["string", "null"]},
        "state": {"type": "string", "enum": ["visible", "hidden", "attached"]},
        "say": {"type": ["string", "null"]},
        "settle_ms": {"type": "integer"},
        "min_duration_sec": {"type": "number"},
        "destructive": {"type": "boolean"},
        # script mode: the 1-based number of the presenter-script cue this step speaks
        "cue": {"type": ["integer", "null"]},
    },
    "required": ["action"],
}

_DECISION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "thought": {"type": "string"},
        "done": {"type": "boolean"},
        "step": _STEP_SCHEMA,
    },
    "required": ["thought", "done"],
}


def resolve_hint(
    project_name: str,
    task_id: int,
    explicit: Path | None,
    profiles_dir: Path = Path("profiles"),
) -> str | None:
    """Load operator guidance for a task: an explicit --hint file, else the
    convention <profiles_dir>/<project>/hints/task-<id>.md. Returns None if absent."""
    if explicit is not None:
        if not explicit.exists():
            raise ScriptGenerationError(f"--hint file not found: {explicit}")
        return explicit.read_text(encoding="utf-8").strip() or None
    default = profiles_dir / project_name / "hints" / f"task-{task_id}.md"
    if default.exists():
        logger.info("using hint file %s", default)
        return default.read_text(encoding="utf-8").strip() or None
    return None


def fetch_task(profile: ProjectProfile, task_id: int) -> str:
    """Read a work item's text over REST (PAT if set, else the az AAD session)."""
    return tracker_from_profile(profile).work_item_text(task_id)


def _capture_dom(page: Any, test_id_attr: str) -> list[dict[str, Any]]:
    # Full list, uncapped: nth indices must reflect the real DOM, and the
    # formatter below collapses repetition instead of truncating blindly.
    elements: list[dict[str, Any]] = page.evaluate(_CAPTURE_JS, test_id_attr)
    return elements


def _capture_page(page: Any, profile: ProjectProfile, test_id_attr: str) -> list[dict[str, Any]]:
    """The top document plus every visible iframe, as element groups.

    ``page.evaluate`` alone sees only the top document, so an embedded app (a
    cross-origin iframe such as Chorus) was invisible to the model. Each frame is
    read in its own context and its elements carry the iframe selector chain, so
    the suggested locators reach into the frame when replayed.
    """
    groups = [{"label": None, "url": page.url, "elements": _capture_dom(page, test_id_attr)}]
    for info in frame_chains(page, test_id_attr):
        try:
            elements = info["frame"].evaluate(_CAPTURE_JS, test_id_attr)
        except Exception:  # noqa: BLE001 - frame navigated away mid-read
            continue
        for e in elements:
            e["frame"] = info["chain"]
        app = embedded_app_for(profile, info["url"], info["chain"])
        label = app.name if app else (info["title"] or "embedded page")
        groups.append({
            "label": label, "url": info["url"], "chain": info["chain"],
            "description": app.description if app else None, "elements": elements,
        })
    return groups


_MAX_FRAME_LINES = 60  # an embedded app gets its own budget; the host page keeps its own


_QUOTED = re.compile(r'"([^"\n]{2,60})"|“([^”\n]{2,60})”|\*\*([^*\n]{2,60})\*\*')
_NUMBERED = re.compile(r"(?<![\w.])(\d+(?:\.\d+)+)(?![\w.])")  # "6.1", "2.3.4"
_FOCUS_EXTRA = 40  # listing lines the focus may add beyond the normal budget


def focus_patterns(guidance: str | None) -> list[re.Pattern[str]]:
    """What the guidance names on screen — quoted/bold labels and numbered headings
    such as "6.1" — as patterns over an element's name and row/section text.

    A long page (an assessment tree with every row expanded) overflows the listing
    budget in document order, so the row the guidance is about could be cut off
    and never seen by the model. Elements matching these are always listed."""
    if not guidance:
        return []
    # script cues are narration, quoted whole: they name nothing on screen
    guidance = re.sub(r"^\[CUE \d+\].*$", "", guidance, flags=re.M)
    terms: set[str] = set()
    for m in _QUOTED.finditer(guidance):
        term = next(g for g in m.groups() if g).strip()
        if len(term) >= 3:
            terms.add(term)
    pats = [re.compile(re.escape(t), re.I) for t in sorted(terms)]
    pats += [
        re.compile(r"(?<![\w.])" + re.escape(n) + r"(?![\w.])")
        for n in sorted(set(_NUMBERED.findall(guidance)))
    ]
    return pats


_FOCUS_MAX_HITS = 8  # a term matching more elements than this singles nothing out


def _focus_text(e: dict[str, Any]) -> str:
    return f'{e.get("name") or ""} {e.get("context") or ""}'


def _selective(focus: list[re.Pattern[str]], elements: list[dict[str, Any]]) -> list[re.Pattern[str]]:
    """The focus terms that pick out a few elements on this page. A generic label
    the guidance also names ("Add" — one per row of a 46-row table) would flood
    the extra budget and push the one row that matters back out of the listing."""
    texts = [_focus_text(e) for e in elements]
    return [p for p in focus if sum(1 for t in texts if p.search(t)) <= _FOCUS_MAX_HITS]


def _is_focus(e: dict[str, Any], focus: list[re.Pattern[str]]) -> bool:
    text = _focus_text(e)
    return any(p.search(text) for p in focus)


def _format_capture(groups: list[dict[str, Any]], focus: list[re.Pattern[str]] | None = None) -> str:
    out = [_format_elements(groups[0]["elements"], focus=focus) or "(no interactive elements)"]
    for g in groups[1:]:
        frame = g["chain"][0] if len(g["chain"]) == 1 else g["chain"]
        about = f' — {g["description"]}' if g.get("description") else ""
        out.append(
            f'\n=== EMBEDDED FRAME "{g["label"]}"{about}\n'
            f'    another web app shown INSIDE this page (url {g["url"]}); every locator below carries\n'
            f'    "frame": {json.dumps(frame)} — copy it together with the rest of the locator ==='
        )
        listing = _format_elements(g["elements"], max_lines=_MAX_FRAME_LINES, focus=focus)
        out.append(listing or "(no interactive elements yet — still loading, or this embedded app is not signed in)")
    return "\n".join(out)

_PER_SIGNATURE = 4     # examples shown per repeated locator signature
_MAX_LINES = 110       # hard stop for the whole listing


def _format_elements(
    elements: list[dict[str, Any]],
    max_lines: int = _MAX_LINES,
    focus: list[re.Pattern[str]] | None = None,
) -> str:
    # Count each base-locator signature over the FULL list so nth values are
    # exact; long same-signature runs (category links, result tiles) show a few
    # examples plus a summary instead of flooding the element budget.
    focus = _selective(focus, elements) if focus else []
    sigs = [json.dumps(_suggest_locator(e), sort_keys=True) for e in elements]
    totals: dict[str, int] = {}
    for s in sigs:
        totals[s] = totals.get(s, 0) + 1

    lines: list[str] = []
    running: dict[str, int] = {}
    suppressed: dict[str, int] = {}
    truncated = 0
    for i, e in enumerate(elements):
        sig = sigs[i]
        idx = running.get(sig, 0)
        running[sig] = idx + 1
        # what the guidance names is listed past both the repeat cap and the budget
        focused = bool(focus) and _is_focus(e, focus) and len(lines) < max_lines + _FOCUS_EXTRA
        if not focused and idx >= _PER_SIGNATURE and totals[sig] > _PER_SIGNATURE + 1:
            suppressed[sig] = suppressed.get(sig, 0) + 1
            continue
        if not focused and len(lines) >= max_lines:
            truncated += 1
            continue
        loc = _suggest_locator(e)
        known, dom_nth = _dom_nth(e, loc)
        if known:
            if dom_nth is not None:
                loc["nth"] = dom_nth
        elif totals[sig] > 1:
            loc["nth"] = idx
        name = f' "{e["name"]}"' if e.get("name") else ""
        if not name and e.get("icon"):
            name = f' [icon: {e["icon"]}]'
        ctx = f' @ "{e["context"]}"' if e.get("context") and e["context"] != e.get("name") else ""
        disabled = " (disabled)" if not e.get("enabled", True) else ""
        lines.append(
            f'[{i}] {e["role"]}{name}{ctx}{disabled}  -> locator: {json.dumps(loc, separators=(",", ":"))}'
        )
    for sig, count in suppressed.items():
        base = json.dumps(json.loads(sig), separators=(",", ":"))
        lines.append(
            f'[+] {count} more elements share locator {base} — target one with "nth": '
            f'{_PER_SIGNATURE}..{totals[sig] - 1}'
        )
    if truncated:
        lines.append(f"[!] {truncated} further distinct elements omitted (listing budget)")
    return "\n".join(lines)


def _build_prompt(
    task_text: str,
    profile: ProjectProfile,
    url: str,
    taken: list[Step],
    elements: str,
    max_steps: int,
    note: str | None,
    hint: str | None = None,
    observation: str | None = None,
    cues: list[str] | None = None,
    placed: int = 0,
) -> str:
    """The per-turn prompt. With ``cues`` (script mode) ``hint`` is the presenter
    script and the narration is locked: the model pins cue numbers to steps
    instead of writing ``say`` lines."""
    scripted = cues is not None
    routes = "\n".join(f"  {k}: {v}" for k, v in profile.feature_map.items()) or "  (none provided)"
    context = (
        f"\nABOUT THIS APP (background — orients you; the task below is what to demonstrate):\n"
        f"{profile.context.strip()}\n"
        if profile.context and profile.context.strip() else ""
    )
    def _spoken(s: Step) -> str:
        if not s.say:
            return ""
        return f'  // speaks: "{s.say[:60]}..."' if scripted else f'  // say: "{s.say}"'

    history = "\n".join(
        f"  {i}. {s.action} {_step_summary(s)}{_spoken(s)}" for i, s in enumerate(taken)
    ) or "  (none yet)"
    correction = f"\nIMPORTANT — your previous decision was rejected: {note}\n" if note else ""
    happened = f"\nWHAT HAPPENED AFTER YOUR LAST STEP: {observation}\n" if observation else ""
    embedded = (
        "\nEMBEDDED APPS (shown inside this app in an iframe):\n"
        + "\n".join(f"  {a.name}: {a.description or ''}".rstrip() for a in profile.embedded_apps)
        + "\n"
        if profile.embedded_apps else ""
    )
    if scripted:
        guidance = f"\n{_script_guidance(hint or '', cues or [], placed)}\n"
    else:
        guidance = (
            f"\nOPERATOR GUIDANCE — the person who built this feature wrote the steps below.\n"
            f"Follow them closely; they OVERRIDE your own guesses about what to click:\n{hint}\n"
            if hint else ""
        )
    act = _SCRIPT_ACT if scripted else _FREE_ACT
    mutations = _SCRIPT_MUTATIONS if scripted else _FREE_MUTATIONS
    length = (
        "- Follow the script's stage directions in order, then finish. Unscripted set-up\n"
        "  navigation is fine; do not add tangents the script doesn't ask for."
        if scripted else "- Keep the whole demo to ~8-12 narrated steps. Be concise and concrete."
    )
    return f"""You are authoring a short, NON-DESTRUCTIVE product demo of a web-app feature by
walking its UI one action at a time. I (the runner) execute each action you
return and reply with the new page state; you never control the browser directly.
{context}{embedded}
FEATURE TO DEMONSTRATE (from the issue tracker):
{task_text}
{guidance}
APP: {profile.name}  —  CURRENT URL: {url}
KNOWN ROUTES (locale-free; usable with the `goto` action):
{routes}

STEPS TAKEN SO FAR ({len(taken)}/{max_steps} max):
{history}
{correction}{happened}
INTERACTIVE ELEMENTS ON THE CURRENT PAGE — pick one and COPY its `locator` object
EXACTLY (do not combine strategies or invent selectors). The ` @ "..."` suffix is
the element's SECTION/row — when guidance names a section (e.g. the *Manufacturer*
filter, not *Program operator*), pick an element whose ` @ "..."` matches it:
{elements}

Return ONE decision as JSON matching the provided schema:
{act}

RULES:
- You always start ALREADY SIGNED IN. If a sign-in/login page ever appears, do NOT
  attempt to log in (never fill credentials): set done=true immediately and say why
  in `thought` — authentication is handled outside this loop.
- `goto` paths are LOCALE-FREE (write /search?x=1, not /en/search?x=1). If guidance
  contains a full URL, you may pass it verbatim (http://...) — the runner accepts
  both — but never hand-build a path that repeats the locale prefix.
- After every goto, compare CURRENT URL with what you requested: a different path
  means the app redirected — your path was wrong; fix the path, don't wait for
  elements that will never come.
- Loading spinners: to wait for loading to FINISH, use wait_for with state="hidden"
  on the spinner element. Never wait for a spinner to become visible.
- If you are on the RIGHT page but the element the guidance describes is nowhere in
  the elements list after loading settles, do not keep hunting (no blind scrolling
  or key presses): set done=true and state exactly what is missing in `thought` —
  the feature may not be deployed in this environment.
- If OPERATOR GUIDANCE is present, follow its sequence step by step, and let it OVERRIDE
  the feature title/description when they differ — the guidance is the source of truth for
  what to click (e.g. if guidance says demonstrate the *Manufacturer* filter, do that even
  if the task title mentions *Program operator*). When it names a specific button/menu
  label, click that EXACT label when it appears in the elements list — do NOT substitute a
  similar-looking one. If the named element isn't visible yet, use `wait_for` or `dwell`
  rather than improvising a different path.
- Elements under an EMBEDDED FRAME header live in another app inside this page. Their
  locator's "frame" key is REQUIRED — keep it. A click in the host page can change what
  the frame shows (and vice versa): after such a click, check the frame's listing.
- Icon-only buttons are listed as `[icon: ...]` with a css locator (e.g. a three-dot /
  kebab menu is `MoreVertIcon`); pick the one whose ` @ "..."` row matches the object you mean.
- If an embedded frame lists no elements or shows a sign-in screen, it is not signed in:
  do not try to log in there; demonstrate what the host page shows and finish.
- A locator uses EXACTLY ONE strategy. For named links/buttons use {{"role":...,"name":...}} —
  never {{"role":...,"text":...}}.
{mutations}
- Reach the feature by navigating (goto known routes, click into a project/record).
{length}
"""


_FREE_ACT = """- To act: set done=false and provide `step`. Copy the `locator` shown for the
  element you choose. Add a first-person `say` narration (<= ~30 words) for steps
  worth narrating; omit `say` for trivial navigation. Use `settle_ms` (600-1500)
  after actions that load data.
- To finish: set done=true (no step). Finish once the feature is clearly shown AND
  any dialog has been cancelled/closed."""

_SCRIPT_ACT = """- To act: set done=false and provide `step`. Copy the `locator` shown for the
  element you choose. NEVER write `say` — the narration is the presenter's script.
  Instead set `cue` to the number of the NEXT script cue when this step puts on screen
  what that cue talks about; the cue is spoken right after the step runs, while the
  screen holds still. Omit `cue` for set-up steps that come before it. To speak a cue
  over something already on screen, use `highlight` (or `hover`) on the element it
  talks about, or a `dwell`, with that `cue`. Use `settle_ms` (600-1500) after
  actions that load data.
- To finish: set done=true (no step), once every stage direction is done AND every
  cue has been placed."""

_FREE_MUTATIONS = """- NEVER click destructive or data-mutating confirmations (Delete, Remove, Save,
  Confirm, or a final "Copy" that commits changes). Demonstrate the flow, then
  Cancel/close. Set step.destructive=true if a step could mutate data."""

_SCRIPT_MUTATIONS = """- The script is the operator's authorisation: when a stage direction says Save, Add,
  Copy or Paste, do it. NEVER click Delete or Remove. Anything else that commits data
  and that the script does NOT ask for: Cancel/close instead."""


def _script_guidance(script: str, cues: list[str], placed: int) -> str:
    if placed < len(cues):
        nxt = cues[placed]
        status = (
            f"CUES PLACED: {placed} of {len(cues)}. NEXT CUE TO PLACE: {placed + 1} — "
            f'"{nxt[:140]}{"..." if len(nxt) > 140 else ""}"'
        )
    else:
        status = f"ALL {len(cues)} CUES PLACED — finish the remaining stage directions, then done=true."
    return (
        "PRESENTER SCRIPT — the talk track for this part of the demo. [DO] lines are the\n"
        "presenter's stage directions: follow them in order — they OVERRIDE your own\n"
        "guesses about what to click. [CUE n] lines are narration spoken word for word;\n"
        "pin each one, in order, to the step after which it should be heard.\n"
        f"{script}\n\n{status}"
    )



def _step_summary(s: Step) -> str:
    if s.action == "goto":
        return s.path or ""
    if s.locator is not None:
        loc = s.locator.model_dump(exclude_none=True)
        return json.dumps(loc, separators=(",", ":"))
    return ""


def _prepare_step(raw_step: dict[str, Any]) -> tuple[Step | None, str | None]:
    """Validate one proposed step, coercing the common role+text -> role+name slip."""
    raw = {k: v for k, v in raw_step.items() if v is not None and k not in ("destructive", "cue")}
    loc = raw.get("locator")
    if isinstance(loc, dict):
        if "role" in loc and "text" in loc and "name" not in loc:
            loc["name"] = loc.pop("text")
        elif "text" in loc and "name" in loc:
            loc.pop("text")
    try:
        return Step.model_validate(raw), None
    except Exception as exc:  # noqa: BLE001
        return None, str(exc).splitlines()[0]


def _place_cue(step: Step, cue: object, cues: list[str], placed: int) -> int:
    """Give ``step`` the narration of script cue ``cue`` (1-based); returns the new
    count of placed cues. A cue that jumps ahead also carries the ones it skipped,
    so the script is still spoken complete and in order; a stale or missing cue
    number leaves the step silent."""
    if isinstance(cue, bool) or not isinstance(cue, int) or not placed < cue <= len(cues):
        return placed
    step.say = " ".join(cues[placed:cue])
    return cue


def _is_destructive(decision_step: dict[str, Any], step: Step) -> bool:
    if decision_step.get("destructive"):
        return True
    name = (step.locator.name or step.locator.text or "").lower() if step.locator else ""
    return any(d in name for d in _DESTRUCTIVE)


# Playwright's call log says WHY an action timed out; "Timeout exceeded" alone left
# the model retrying the same click on an element an open dialog was covering.
_FAILURE_REASONS = (
    ("intercepts pointer events", "another element is covering it — most likely a dialog, menu or "
     "overlay your previous step OPENED. Look at the elements list: act inside that dialog, or close it"),
    ("element is not visible", "it exists but is hidden (collapsed section, closed menu, or hidden "
     "until hover/selection) — reveal it first, or pick a visible element"),
    ("element is not enabled", "it is disabled right now"),
    ("outside of the viewport", "it is outside the visible page area"),
    ("detached from the dom", "the page re-rendered while acting on it"),
)


def _failure_reason(exc: Exception) -> str:
    text = str(exc)
    low = text.lower()
    for needle, reason in _FAILURE_REASONS:
        if needle in low:
            return reason
    if "timeout" in low and "resolved to" not in low:
        return "no element on the page matches that locator any more (the page changed)"
    return text.splitlines()[0]


def _execute(page: Any, profile: ProjectProfile, step: Step, locale: str, test_id_attr: str) -> str | None:
    """Execute a step; auto-disambiguate an ambiguous locator with nth=0. Returns
    an error note on failure, else None."""
    try:
        _run_step(page, profile, step, locale, test_id_attr, highlight=False)
        return None
    except Exception as exc:  # noqa: BLE001
        failure: Exception = exc
        if "strict mode violation" in str(exc) and step.locator is not None and step.locator.nth is None:
            step.locator.nth = 0
            try:
                _run_step(page, profile, step, locale, test_id_attr, highlight=False)
                return None
            except Exception as exc2:  # noqa: BLE001
                failure = exc2
        return f"that step failed to run: {_failure_reason(failure)}. Pick a different element."


def generate_flow(
    profile: ProjectProfile,
    task_id: int,
    task_text: str,
    backend: DecisionBackend,
    *,
    storage_state: str | None,
    max_steps: int = 14,
    headless: bool = True,
    hint: str | None = None,
    on_progress: ProgressFn | None = None,
    cues: list[str] | None = None,
) -> FlowSpec:
    """Run the supervised loop and return a validated FlowSpec.

    With ``cues`` (script mode) ``hint`` is the presenter script for this beat and
    every cue ends up spoken verbatim, in order: the model pins each to a step, and
    any it never placed are appended as dwell steps so no narration is lost.
    """
    sync_playwright = _import_playwright()
    placed = 0
    nudged_done = False
    focus = focus_patterns(hint)
    locale = profile.default_locale
    test_id_attr = profile.selectors.test_id_attribute
    vp = profile.viewport
    taken: list[Step] = []
    note: str | None = None
    invalid_streak = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        ctx = browser.new_context(
            viewport={"width": vp.width, "height": vp.height},
            storage_state=storage_state if storage_state and Path(storage_state).exists() else None,
        )
        # Fail fast during exploration: a wrong locator should cost seconds, not
        # a 20s stall per turn. (Recording uses its own timeout.) Page loads get
        # longer: several generations at once can make a cold page take >10s.
        ctx.set_default_timeout(10000)
        ctx.set_default_navigation_timeout(_NAV_TIMEOUT_MS)
        restore_session_storage(ctx, storage_state)
        start_url = profile.route("/", locale)
        page = ctx.new_page()
        popups = PopupWatcher(ctx, page, profile, step_timeout_ms=10000)
        page.goto(start_url, wait_until="domcontentloaded")
        page.wait_for_timeout(2500)

        def _gated() -> bool:
            return bool(profile.auth.sign_in_path) and profile.auth.sign_in_path in page.url

        if _gated():
            # The preflight passed but the session died between then and now — app
            # tokens are often short-lived (an hour is common). Refresh once and
            # restart in a fresh context rather than failing a whole job on it.
            report(on_progress, "generate", "hit the sign-in gate — refreshing the session")
            try:
                storage_state = ensure_session(profile)
            except Exception as exc:  # noqa: BLE001 - surfaced as a generation error below
                ctx.close()
                browser.close()
                raise ScriptGenerationError(
                    "The app presented its sign-in page and the session could not be "
                    f"refreshed: {str(exc).splitlines()[0]}\n"
                    f"Refresh manually: demo-narrator demo-auth --project {profile.name}"
                ) from exc
            ctx.close()
            ctx = browser.new_context(
                viewport={"width": vp.width, "height": vp.height},
                storage_state=storage_state if storage_state and Path(storage_state).exists() else None,
            )
            ctx.set_default_timeout(10000)
            ctx.set_default_navigation_timeout(_NAV_TIMEOUT_MS)
            restore_session_storage(ctx, storage_state)
            page = ctx.new_page()
            popups = PopupWatcher(ctx, page, profile, step_timeout_ms=10000)
            page.goto(start_url, wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
            if _gated():
                ctx.close()
                browser.close()
                raise ScriptGenerationError(
                    "The app still presents its sign-in page after refreshing the session. "
                    "Check the E2E credentials in .env and that auth.login_recipe still "
                    f"matches the app's login page: demo-narrator demo-auth --project {profile.name}"
                )

        observation: str | None = None
        warned_auth = False
        failed_sigs: dict[str, int] = {}
        try:
            for turn in range(max_steps):
                settle(page)  # let progressively-rendered content finish before reading
                notes = popups.drain() + ensure_embedded_signed_in(page, popups)
                if notes:
                    settle(page)  # a completed embedded sign-in re-renders its frame
                    observation = " ".join(filter(None, [observation, *notes]))
                if popups.auth_blocked and not warned_auth:
                    warned_auth = True
                    report(
                        on_progress, "generate",
                        "an embedded app inside the page needs its own sign-in — run the manual "
                        "login and sign in to it in the pop-up, then generate again",
                    )
                elements = _format_capture(_capture_page(page, profile, test_id_attr), focus)
                decision = backend.ask(
                    _build_prompt(
                        task_text, profile, page.url, taken, elements, max_steps, note, hint,
                        observation, cues, placed,
                    ),
                    _DECISION_SCHEMA,
                )
                observation = None
                thought = str(decision.get("thought", ""))[:100]
                logger.info("gen turn %d: %s", turn, thought)
                report(on_progress, "generate", f"task {task_id} turn {turn + 1}/{max_steps}: {thought}")
                if decision.get("done") or not decision.get("step"):
                    if cues is not None and placed < len(cues) and not nudged_done:
                        # finishing early would leave the rest of the script spoken over
                        # the last screen; ask once to keep going before accepting it
                        nudged_done = True
                        note = (f"you finished with cues {placed + 1}..{len(cues)} not placed. Carry "
                                "on with the script's stage directions and place them; finish only "
                                "if the screen they describe really cannot be reached.")
                        continue
                    break

                step, err = _prepare_step(decision["step"])
                if err or step is None:
                    invalid_streak += 1
                    note = f"invalid step ({err}). Copy a locator EXACTLY as shown."
                    logger.warning("invalid step #%d: %s", invalid_streak, err)
                    if invalid_streak >= 3:
                        break
                    continue
                invalid_streak, note = 0, None
                if cues is not None:
                    step.say = None  # the script owns the narration

                if cues is not None and _is_destructive({}, step):
                    # the script authorises Save/Copy, never Delete/Remove: refuse, keep going
                    note = "that step deletes or removes data and is never allowed — skip it."
                    logger.info("refused destructive step in script mode: %s", _step_summary(step))
                    continue
                if cues is None and _is_destructive(decision["step"], step):
                    logger.info("recorded but did NOT execute destructive step")
                    taken.append(step)
                    break

                sig = f"{step.action} {_step_summary(step)}"
                if failed_sigs.get(sig, 0) >= 2:
                    note = (f"you already tried `{sig}` twice and it failed both times — do NOT "
                            "propose it again. Re-read the elements list: the page has changed.")
                    logger.warning("refused repeated failing step %s", sig)
                    continue
                exec_err = _execute(page, profile, step, locale, test_id_attr)
                if exec_err:
                    failed_sigs[sig] = failed_sigs.get(sig, 0) + 1
                    note = exec_err
                    logger.warning(exec_err)
                    continue
                if step.settle_ms:
                    page.wait_for_timeout(step.settle_ms)
                if cues is not None:
                    placed = _place_cue(step, decision["step"].get("cue"), cues, placed)
                taken.append(step)
                logger.info("  executed %s %s", step.action, _step_summary(step))
            snapshot_session_storage(page, profile, storage_state)
        finally:
            ctx.close()
            browser.close()

    if cues is not None and placed < len(cues):
        left = len(cues) - placed
        logger.warning("%d script cue(s) were never placed; they are spoken at the end", left)
        report(on_progress, "generate",
               f"{left} of {len(cues)} script cues had no matching step — spoken over the last screen")
        taken += [Step(action="dwell", say=c) for c in cues[placed:]]
    if not taken:
        raise ScriptGenerationError("Claude produced no usable steps for this task.")

    title = _title_from_task(task_text, task_id)
    taken = ensure_opening_goto(taken)
    # viewport is left unset (None) so it inherits the profile's — avoids a
    # noisy `viewport: {}` in the serialized flow.
    return FlowSpec(
        version=1,
        name=f"task-{task_id}-generated",
        title=title,
        project=profile.name,
        locale=locale,
        beats=[Beat(task=task_id, title=title, steps=taken)],
    )


DEMO_NARRATION_STYLE = """You are writing the spoken voiceover for a product demo video.
Rewrite each narration line so it is:
- Concise: ONE sentence, <= 24 words, natural spoken English.
- Descriptive of what the viewer sees happen on screen — NOT an instruction to yourself.
    Good: "Selecting an object activates the Actions button for that sub-element."
    Bad:  "Let's click the checkbox to demonstrate the bulk-selection feature."
- Free of meta-commentary about requirements ("as specified", "matching the acceptance
  criteria", "just as expected", "to demonstrate").
- Cohesive as a sequence: the first line introduces the feature; later lines flow on.
- Present tense, active voice; avoid "Let's" filler unless it genuinely reads well."""


def ensure_opening_goto(steps: list[Step]) -> list[Step]:
    """Prepend a `goto /` unless the flow already opens with one.

    Exploration starts on the app's home page, so the model never has to emit the
    opening navigation and usually proposes a click as its first step. Recording a
    flow like that starts from a blank page instead: the app is never opened, so
    every locator times out and the beat records as a white screen. Making the
    implicit start explicit keeps a generated flow replayable on its own.
    """
    if steps and steps[0].action == "goto":
        return steps
    logger.info("prepended the opening `goto /` the explorer started from")
    return [Step(action="goto", path="/", settle_ms=1200), *steps]


def dedupe_steps(steps: list[Step]) -> list[Step]:
    """Drop consecutive steps that repeat the same action/locator/value.

    A dropped repeat's narration moves onto the step it repeats, so no line is
    lost; dwells are never repeats (each is its own hold, often a script cue)."""
    out: list[Step] = []
    last_key: tuple[Any, ...] | None = None
    for s in steps:
        loc = s.locator.model_dump(exclude_none=True) if s.locator else None
        key = (s.action, json.dumps(loc, sort_keys=True), s.value, s.path, s.keys)
        if key == last_key and s.action != "dwell":
            logger.info("deduped repeated step: %s %s", s.action, _step_summary(s))
            if s.say:
                out[-1].say = f"{out[-1].say} {s.say}" if out[-1].say else s.say
            continue
        out.append(s)
        last_key = key
    return out


def _narrated(steps: list[Step]) -> list[Step]:
    return [s for s in steps if s.say]


def polish_narration(
    flow: FlowSpec, task_text: str, backend: DecisionBackend, style: str = DEMO_NARRATION_STYLE
) -> None:
    """Rewrite all `say:` lines together (one Claude call) for concision + cohesion.

    Mutates the flow in place. On any mismatch/failure the originals are kept.
    """
    targets = [s for beat in flow.beats for s in _narrated(beat.steps)]
    if not targets:
        return
    listing = "\n".join(
        f'{i + 1}. [{s.action} {_step_summary(s)}] "{s.say}"' for i, s in enumerate(targets)
    )
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"narrations": {"type": "array", "items": {"type": "string"}}},
        "required": ["narrations"],
    }
    prompt = (
        f"{style}\n\nFEATURE (context):\n{task_text[:1200]}\n\n"
        f"CURRENT NARRATION LINES — rewrite each, keep exactly {len(targets)} lines in order:\n"
        f"{listing}\n\nReturn JSON {{\"narrations\": [...]}} with exactly {len(targets)} rewritten lines."
    )
    try:
        result = backend.ask(prompt, schema)
        rewritten = result.get("narrations", [])
    except ScriptGenerationError as exc:
        logger.warning("narration polish skipped: %s", exc)
        return
    if not isinstance(rewritten, list) or len(rewritten) != len(targets):
        logger.warning(
            "narration polish returned %s lines (expected %d); keeping originals.",
            len(rewritten) if isinstance(rewritten, list) else "?", len(targets),
        )
        return
    for step, new_say in zip(targets, rewritten):
        if isinstance(new_say, str) and new_say.strip():
            step.say = new_say.strip()
    logger.info("polished %d narration lines.", len(targets))



def regenerate_say(
    flow: FlowSpec,
    beat_index: int,
    step_index: int,
    task_text: str,
    backend: DecisionBackend,
    style: str = DEMO_NARRATION_STYLE,
) -> str:
    """Rewrite the `say:` of one step, with its neighbours as context.

    The single-step sibling of `polish_narration`: the narration editor rewrites
    one line at a time, and a whole-flow call would churn lines the user has
    already approved. Returns the new line; the caller decides whether to keep it.
    """
    try:
        beat = flow.beats[beat_index]
        step = beat.steps[step_index]
    except IndexError as exc:
        raise ScriptGenerationError(
            f"step {beat_index}/{step_index} is out of range for this flow"
        ) from exc

    def _line(i: int, s: Step) -> str:
        marker = " <- REWRITE THIS ONE" if i == step_index else ""
        said = f' "{s.say}"' if s.say else " (no narration)"
        return f"{i + 1}. [{s.action} {_step_summary(s)}]{said}{marker}"

    context = "\n".join(_line(i, s) for i, s in enumerate(beat.steps))
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"narration": {"type": "string"}},
        "required": ["narration"],
    }
    prompt = (
        f"{style}\n\nFEATURE (context):\n{task_text[:1200]}\n\n"
        f"BEAT STEPS (narration in sequence):\n{context}\n\n"
        f"Rewrite ONLY the narration for step {step_index + 1} "
        f"({step.action} {_step_summary(step)}). It must follow on naturally from the "
        f"line before it and not repeat what the surrounding lines already say.\n"
        f'Return JSON {{"narration": "..."}} with a single sentence.'
    )
    result = backend.ask(prompt, schema)
    new_say = result.get("narration")
    if not isinstance(new_say, str) or not new_say.strip():
        raise ScriptGenerationError("the model returned no narration for this step")
    return new_say.strip()

def refine_flow(
    flow: FlowSpec, task_text: str, backend: DecisionBackend, *, polish: bool = True
) -> FlowSpec:
    """Deterministic dedupe + optional Claude narration polish."""
    for beat in flow.beats:
        beat.steps = dedupe_steps(beat.steps)
    if polish:
        polish_narration(flow, task_text, backend)
    return flow


def _title_from_task(task_text: str, task_id: int) -> str:
    for line in task_text.splitlines():
        line = line.strip()
        if line.startswith("## "):
            # "## [90396] Product Backlog Item: LCA - Project - Copy ... (In Progress)"
            body = line[3:]
            if ":" in body:
                body = body.split(":", 1)[1]
            return body.rsplit("(", 1)[0].strip() or f"Task {task_id}"
    return f"Task {task_id}"
