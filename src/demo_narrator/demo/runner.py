"""Playwright runner: execute a flow spec against a running app, record video,
and capture a per-step timeline for audio-driven narration placement.
"""

from __future__ import annotations

import logging
import os
import shlex
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import PlaywrightError
from .frames import (
    PopupWatcher,
    embedded_frame_present,
    embedded_signed_out,
    merge_preserved_state,
    read_state,
    restore_session_storage,
    snapshot_session_storage,
)
from .models import FlowSpec, Locator, Step
from .profile import ProjectProfile, expand_env

logger = logging.getLogger(__name__)

BROWSER_ARGS_ENV = "DEMO_NARRATOR_BROWSER_ARGS"


def _launch_args() -> list[str]:
    """Extra Chromium flags for the login launches, from DEMO_NARRATOR_BROWSER_ARGS.

    Escape hatch for local host/port quirks — chiefly an IdP that pins a client's
    redirect_uri to an origin the app no longer serves, where the callback has to
    be pointed at scripts/oauth_callback_shim.py. Quote flags whose value contains
    spaces; parsing is shell-like."""
    raw = os.environ.get(BROWSER_ARGS_ENV, "").strip()
    return shlex.split(raw) if raw else []

_HIGHLIGHT_JS = (
    "(el) => { const o = el.style.outline; el.style.outline='3px solid #7b2ff7';"
    " el.style.outlineOffset='2px'; setTimeout(()=>{el.style.outline=o;}, 900); }"
)


@dataclass(frozen=True)
class StepTiming:
    index: int
    action: str
    task: int | None
    say: str | None
    start_sec: float   # video-time when this step's narration should start
    hold_sec: float    # dwell applied (narration duration or min_duration)


@dataclass
class RunResult:
    video_path: Path
    timings: list[StepTiming] = field(default_factory=list)
    total_sec: float = 0.0


def _import_playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - exercised via install docs
        raise PlaywrightError(
            "Playwright is not installed. Install the demo extra:\n"
            '  pip install "demo-narrator[demo]"\n'
            "then download the browser:\n"
            "  python -m playwright install chromium"
        ) from exc
    return sync_playwright


def _resolve(root: Any, spec: Locator, test_id_attr: str) -> Any:
    # An element inside an <iframe> resolves through frame_locator — this works
    # for cross-origin frames too (Playwright drives them over CDP).
    for frame_sel in spec.frame_chain():
        root = root.frame_locator(frame_sel)
    scope = _resolve(root, spec.within, test_id_attr) if spec.within else root
    if spec.testid is not None:
        loc = scope.get_by_test_id(spec.testid)
    elif spec.role is not None:
        loc = scope.get_by_role(spec.role, name=spec.name) if spec.name else scope.get_by_role(spec.role)
    elif spec.label is not None:
        loc = scope.get_by_label(spec.label)
    elif spec.placeholder is not None:
        loc = scope.get_by_placeholder(spec.placeholder)
    elif spec.text is not None:
        loc = scope.get_by_text(spec.text)
    elif spec.css is not None:
        loc = scope.locator(spec.css)
    else:  # pragma: no cover - guarded by model validation
        raise PlaywrightError(f"locator has no strategy: {spec!r}")
    if spec.nth is not None:
        loc = loc.nth(spec.nth)
    return loc


def _flash(page: Any, loc: Any) -> None:
    try:
        # Evaluated in the element's own frame: a handle from an iframe can't be
        # passed into the top page's evaluate.
        loc.first.evaluate(_HIGHLIGHT_JS, timeout=1500)
        page.wait_for_timeout(350)
    except Exception:  # noqa: BLE001 - highlight is best-effort cosmetic
        pass


def run_flow(
    profile: ProjectProfile,
    flow: FlowSpec,
    *,
    out_dir: Path,
    storage_state: str | None,
    durations: dict[int, float] | None = None,
    default_dwell: float = 2.5,
    default_timeout_ms: int = 20000,
    headless: bool = True,
    highlight: bool = True,
) -> RunResult:
    """Run ``flow`` and record it. ``durations`` maps a global step index to the
    seconds of narration synthesized for that step (audio-driven pacing)."""
    durations = durations or {}
    test_id_attr = profile.selectors.test_id_attribute
    locale = flow.locale or profile.default_locale
    vp = flow.viewport or profile.viewport
    viewport = {"width": vp.width, "height": vp.height}

    videos_dir = out_dir / "video"
    videos_dir.mkdir(parents=True, exist_ok=True)

    sync_playwright = _import_playwright()
    result = RunResult(video_path=Path())
    ref = {"t0": time.time()}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        ctx = browser.new_context(
            viewport=viewport,
            storage_state=storage_state if storage_state and Path(storage_state).exists() else None,
            record_video_dir=str(videos_dir),
            record_video_size=viewport,
        )
        ctx.set_default_timeout(default_timeout_ms)
        restore_session_storage(ctx, storage_state)
        page = ctx.new_page()
        popups = PopupWatcher(ctx, page, profile, step_timeout_ms=default_timeout_ms)
        ref["t0"] = time.time()  # video starts ~here; anchor the narration timeline

        # A new page sits on about:blank. Generation explores from the app's home
        # page, so a generated flow's first step is usually a click, not a goto —
        # without this the whole beat would be recorded against a blank white page
        # and every locator would time out. Flows that DO open with a goto are
        # unaffected: their own navigation simply follows this one. Kept AFTER t0
        # so this load stays inside the recorded timeline, exactly as an opening
        # `goto` step's own load does.
        try:
            page.goto(profile.route("/", locale), wait_until="domcontentloaded")
            settle(page)
            _settle_popups(page, popups)
        except Exception as exc:  # noqa: BLE001 - the flow may still open with its own goto
            logger.warning("could not open %s before the flow: %s", profile.base_url, exc)

        def now() -> float:
            return time.time() - ref["t0"]

        try:
            for gi, (task, st) in enumerate(flow.flat_steps()):
                # Best-effort: a single flaky step must not abort a long multi-beat
                # recording. A failed step is skipped WITHOUT its narration hold, so a
                # broken beat stays short instead of lingering on the wrong screen.
                failed = False
                try:
                    try:
                        _run_step(page, profile, st, locale, test_id_attr, highlight)
                    except Exception as exc:  # noqa: BLE001
                        if st.locator is None:
                            raise
                        # Replay runs faster than exploration did (no model thinking time
                        # between steps), so an element that loads slowly — a button that
                        # appears once an iframe finishes loading — is often just not there
                        # YET. Wait for the page and its frames to settle, then try again.
                        logger.info("step %d not ready (%s); settling and retrying",
                                    gi, str(exc).splitlines()[0])
                        settle(page)
                        _run_step(page, profile, st, locale, test_id_attr, highlight)
                    if st.settle_ms:
                        page.wait_for_timeout(st.settle_ms)
                    _settle_popups(page, popups)
                except Exception as exc:  # noqa: BLE001
                    failed = True
                    logger.warning(
                        "step %d (%s) failed; skipping: %s",
                        gi, st.action, str(exc).splitlines()[0],
                    )

                start = now()
                hold = 0.0
                if not failed:
                    if st.say:
                        hold = max(durations.get(gi, default_dwell), st.min_duration_sec)
                    elif st.min_duration_sec:
                        hold = st.min_duration_sec
                    if hold:
                        page.wait_for_timeout(int(hold * 1000))

                result.timings.append(
                    StepTiming(gi, st.action, task, st.say, round(start, 3), round(hold, 3))
                )
                logger.info(
                    "step %2d %-9s start=%6.2fs hold=%4.1fs %s",
                    gi, st.action, start, hold, (st.say or "")[:60],
                )
        except Exception as exc:  # noqa: BLE001 - unexpected fatal (page crash, etc.)
            ctx.close()
            browser.close()
            raise PlaywrightError(f"Recording failed: {exc}") from exc

        result.total_sec = now()
        page.wait_for_timeout(300)
        snapshot_session_storage(page, profile, storage_state)
        if popups.auth_blocked:
            logger.warning(
                "an embedded app needed a manual sign-in during recording (%s); refresh it with "
                "`demo-narrator demo-auth --project %s --show-browser` and sign in to it in the pop-up",
                popups.auth_blocked, profile.name,
            )
        video = page.video
        ctx.close()  # video is flushed to disk on context close
        browser.close()
        if video:
            src = Path(video.path())
            dst = out_dir / "recording.webm"
            if src.exists():
                src.replace(dst)
                result.video_path = dst
    if not result.video_path.exists():
        raise PlaywrightError("Recording produced no video file.")
    return result


_QUIESCE_JS = (
    "() => document.querySelectorAll("
    "'button,a[href],input,textarea,select,[role],[data-testid],h1,h2,h3').length"
)


def _dom_size(page: Any) -> int:
    """Interactive-element count across the page AND its frames, so an embedded
    app still loading inside an iframe keeps the page unsettled."""
    total = int(page.evaluate(_QUIESCE_JS))  # a navigating top page raises: caller stops
    for frame in page.frames:
        if frame is page.main_frame:
            continue
        try:
            total += int(frame.evaluate(_QUIESCE_JS))
        except Exception:  # noqa: BLE001 - frame detached/navigating
            pass
    return total


def _settle_popups(page: Any, popups: PopupWatcher) -> list[str]:
    """Resolve pop-ups a step opened; an embedded sign-in that completed changes
    the iframe, so the page is settled again before the next step."""
    notes = popups.drain()
    notes += ensure_embedded_signed_in(page, popups)
    if notes:
        for n in notes:
            logger.info("pop-up: %s", n)
        settle(page)
    return notes


_SIGN_IN_WAIT_MS = 20000
_SIGN_IN_TRIES = 3
_FOLLOW_UP_WATCH_MS = 12000


def _click_follow_ups(page: Any, profile: ProjectProfile, app_name: str, steps: list[Step]) -> None:
    pending = [st for st in steps if st.locator is not None]
    waited = 0
    while pending and waited < _FOLLOW_UP_WATCH_MS:
        for st in list(pending):
            assert st.locator is not None
            try:
                visible = _resolve(page, st.locator, profile.selectors.test_id_attribute).first.is_visible()
            except Exception:  # noqa: BLE001 - frame reloading
                visible = False
            if not visible:
                continue
            try:
                _run_embedded_step(page, profile, st)
                logger.info("%s sign-in follow-up done: %s", app_name, st.locator.name or st.locator.text)
            except Exception as exc:  # noqa: BLE001
                logger.info("%s sign-in follow-up failed: %s", app_name, str(exc).splitlines()[0])
            pending.remove(st)
        page.wait_for_timeout(500)
        waited += 500


def _run_embedded_step(page: Any, profile: ProjectProfile, st: Step) -> None:
    _run_step(page, profile, st, profile.default_locale,
              profile.selectors.test_id_attribute, highlight=False)
    if st.settle_ms:
        page.wait_for_timeout(st.settle_ms)


def ensure_embedded_signed_in(page: Any, popups: PopupWatcher) -> list[str]:
    """Sign an embedded app in when its frame shows the signed-out screen.

    Runs the app's ``sign_in_steps`` (e.g. click "Sign in" inside the frame) once
    per run; the pop-up that opens completes by itself when the identity server
    session saved in the storage state is live. If it needs a person, the pop-up
    watcher closes it and records ``auth_blocked``.
    """
    profile = popups.profile
    notes: list[str] = []
    for app in profile.embedded_apps:
        tries = popups.sign_in_tries.get(app.name, 0)
        if not app.sign_in_steps or tries >= _SIGN_IN_TRIES:
            continue
        if not (embedded_frame_present(page, app) and embedded_signed_out(page, app)):
            continue  # not loaded yet (a frame can sit blank for seconds) or signed in
        settle(page)  # the frame appears before it can be clicked; let it finish rendering
        if not embedded_signed_out(page, app):
            continue  # it signed in by itself while loading
        popups.sign_in_tries[app.name] = tries + 1
        logger.info("%s shows its sign-in screen — signing it in (attempt %d)", app.name, tries + 1)
        first, *follow_ups = app.sign_in_steps
        try:
            _run_embedded_step(page, profile, first)
        except Exception as exc:  # noqa: BLE001 - not clickable yet: try again after the next step
            logger.info("%s sign-in click failed: %s", app.name, str(exc).splitlines()[0])
            continue
        # the IdP pop-up completes (and closes) in a few seconds with a live session
        waited = 0
        while waited < _SIGN_IN_WAIT_MS and embedded_signed_out(page, app):
            notes += popups.drain()
            page.wait_for_timeout(1000)
            waited += 1000
        notes += popups.drain()
        # Follow-ups (a role picker, a cookie banner) show up only on some sign-ins,
        # and at varying delays after it. Watch for them for a bounded time and click
        # each as it appears: a single short wait missed a late role picker, which
        # then blocked the embedded app for the rest of the beat.
        _click_follow_ups(page, profile, app.name, follow_ups)
        settle(page)
        if embedded_signed_out(page, app):
            notes.append(f"{app.name} is still NOT signed in (its sign-in needs a person).")
        else:
            notes.append(f"{app.name} was signed in automatically inside its frame.")
    return notes
# Content can arrive in waves with multi-second gaps (this app's search page
# plateaus ~4s, then a second xhr triples the DOM and adds the real filter
# panel). Read the page only once the interactive-element count has held steady
# LONGER than that gap — spinner-hidden and networkidle both fire inside the gap.
_QUIESCE_STEP_MS = 750
_QUIESCE_STABLE = 6            # ~4.5s of no change before we call it settled
_QUIESCE_CAP_MS = 16000


def settle(page: Any) -> None:
    """Wait until the page stops rendering (adaptive DOM quiescence) before it is
    read or acted on, so neither the digest nor a click hits a half-loaded screen.
    Static pages settle in ~4.5s; progressively-rendered ones wait for their last
    wave. Bounded to ~16s."""
    prev, stable, waited = -1, 0, 0
    while waited < _QUIESCE_CAP_MS:
        page.wait_for_timeout(_QUIESCE_STEP_MS)
        waited += _QUIESCE_STEP_MS
        try:
            count = _dom_size(page)
        except Exception:  # noqa: BLE001 - navigating; stop settling
            break
        if count == prev and count > 0:
            stable += 1
            if stable >= _QUIESCE_STABLE:
                break
        else:
            stable = 0
        prev = count


def goto_url(profile: ProjectProfile, path: str, locale: str) -> str:
    """Resolve a goto target forgivingly.

    Accepts a full URL (used verbatim), a locale-free path (the documented
    convention), or a path that already carries the locale prefix — hints often
    contain full URLs like http://host/en/search, and models copy them; naive
    prefixing would produce /en/en/search."""
    if path.startswith(("http://", "https://")):
        return path
    prefix = profile.route_prefix.replace("{locale}", locale)
    if prefix and (path == prefix or path.startswith((prefix + "/", prefix + "?"))):
        path = path[len(prefix):] or "/"
    return profile.route(path, locale)


def _run_step(  # noqa: PLR0912
    page: Any, profile: ProjectProfile, st: Step, locale: str, test_id_attr: str, highlight: bool
) -> None:
    loc = _resolve(page, st.locator, test_id_attr) if st.locator else None
    action = st.action

    if action == "goto":
        assert st.path is not None
        page.goto(goto_url(profile, st.path, locale), wait_until="domcontentloaded")
        settle(page)  # wait for progressively-rendered content before the next step
    elif action == "click":
        assert loc is not None
        loc.scroll_into_view_if_needed()
        if highlight:
            _flash(page, loc)
        loc.click()
    elif action == "fill":
        assert loc is not None and st.value is not None
        loc.scroll_into_view_if_needed()
        loc.fill(str(expand_env(st.value)))
    elif action == "press":
        assert st.keys is not None
        (loc or page.keyboard).press(st.keys) if loc else page.keyboard.press(st.keys)
    elif action == "select":
        assert loc is not None and st.value is not None
        loc.select_option(str(expand_env(st.value)))
    elif action == "hover":
        assert loc is not None
        loc.hover()
    elif action in ("scroll_to", "highlight"):
        assert loc is not None
        loc.first.scroll_into_view_if_needed()
        if highlight:
            _flash(page, loc)
    elif action in ("wait_for", "expect"):
        assert loc is not None
        loc.first.wait_for(state=st.state)
    elif action == "dwell":
        pass
    else:  # pragma: no cover - guarded by model validation
        raise PlaywrightError(f"unknown action: {action}")


def _looks_signed_in(profile: ProjectProfile, url: str) -> bool:
    """True when a URL is inside the app and past the auth gate: on the app's own
    host (not an external IdP), not the sign-in path, not an OAuth callback."""
    from urllib.parse import urlparse  # noqa: PLC0415

    base_host = urlparse(profile.base_url).netloc
    parsed = urlparse(url)
    if parsed.netloc != base_host:
        return False
    if profile.auth.sign_in_path and profile.auth.sign_in_path in url:
        return False
    return "/callback" not in parsed.path


def capture_session_interactive(
    profile: ProjectProfile, *, out_state: Path, timeout_sec: int = 300
) -> Path:
    """OAuth-consent-style manual login: open a VISIBLE browser window on this
    machine, let the user complete the app's real login (MFA included), then
    capture the session and close the window. Credentials never pass through
    demo-narrator — only the resulting browser session is stored."""
    sync_playwright = _import_playwright()
    out_state.parent.mkdir(parents=True, exist_ok=True)
    start_path = profile.auth.sign_in_path or "/"
    captured = False
    previous = read_state(out_state)
    # Reuse a still-valid app session: when only an embedded app needs signing in,
    # the person shouldn't have to log in to the app itself again.
    reuse = bool(previous) and not stored_token_expired(str(out_state))
    if reuse:
        start_path = "/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, args=_launch_args())
        try:
            ctx = browser.new_context(
                viewport={"width": 1280, "height": 800},
                storage_state=str(out_state) if reuse else None,
            )
            restore_session_storage(ctx, str(out_state))
            page = ctx.new_page()
            page.goto(profile.route(start_path), wait_until="domcontentloaded", timeout=30000)
            logger.info(
                "manual-login window open for %s — waiting up to %ds for the user to sign in",
                profile.name, timeout_sec,
            )
            deadline = time.time() + timeout_sec
            while time.time() < deadline:
                try:
                    if _looks_signed_in(profile, page.url):
                        page.wait_for_timeout(1500)  # let post-login redirects/cookies settle
                        if _looks_signed_in(profile, page.url):
                            try:
                                _warm_up_embedded(page, profile, deadline)
                            except Exception as exc:  # noqa: BLE001 - keep the app login regardless
                                logger.warning("embedded-app warm-up stopped: %s", exc)
                            ctx.storage_state(path=str(out_state))
                            snapshot_session_storage(page, profile, str(out_state))
                            captured = True
                            break
                    page.wait_for_timeout(1000)
                except Exception:  # noqa: BLE001 - user closed the window / page navigating
                    break
        finally:
            browser.close()

    if not captured:
        raise PlaywrightError(
            f"Manual login was not completed within {timeout_sec}s (or the window was "
            "closed early). Start it again when you're ready."
        )
    merge_preserved_state(previous, out_state)
    logger.info("manual login captured for %s -> %s", profile.name, out_state)
    return out_state


_EMBED_QUIET_SEC = 5


def _warm_up_embedded(page: Any, profile: ProjectProfile, deadline: float) -> None:
    """During a manual login, sign the profile's embedded apps in too.

    Opens each app's ``warmup_path`` (the page its iframe lives on) and waits while
    its sign-in pop-up is open — the person logs in there once — until the iframe
    is attached and no pop-up has been open for a few seconds. Without a
    ``warmup_path`` the person navigates to the iframe themselves. The identity
    server's cookies then land in the saved state, so later pop-ups complete
    silently, and the iframe's own token is snapshotted by the caller.
    """
    for app in profile.embedded_apps:
        if app.warmup_path:
            try:
                page.goto(goto_url(profile, app.warmup_path, profile.default_locale),
                          wait_until="domcontentloaded", timeout=30000)
            except Exception as exc:  # noqa: BLE001 - person can still navigate by hand
                logger.warning("could not open %s warm-up page: %s", app.name, exc)
            settle(page)
            for st in app.open_steps:
                try:
                    _run_step(page, profile, st, profile.default_locale,
                              profile.selectors.test_id_attribute, highlight=False)
                    if st.settle_ms:
                        page.wait_for_timeout(st.settle_ms)
                except Exception as exc:  # noqa: BLE001 - e.g. already connected
                    logger.info("%s open step skipped: %s", app.name, str(exc).splitlines()[0])
            if embedded_signed_out(page, app):
                for st in app.sign_in_steps:  # opens the IdP pop-up for the person
                    try:
                        _run_step(page, profile, st, profile.default_locale,
                                  profile.selectors.test_id_attribute, highlight=False)
                    except Exception as exc:  # noqa: BLE001 - they can click it themselves
                        logger.info("%s sign-in step skipped: %s", app.name, str(exc).splitlines()[0])
        logger.warning(
            ">>> ACTION NEEDED in the browser window: in the %s panel, click its Sign in button and "
            "log in in the pop-up. The window closes by itself ~%ds after %s shows you signed in.",
            app.name, _EMBED_QUIET_SEC, app.name,
        )
        quiet_since: float | None = None
        while time.time() < deadline:
            popup_open = any(pg is not page and not pg.is_closed() for pg in page.context.pages)
            if not popup_open and embedded_frame_present(page, app) and not embedded_signed_out(page, app):
                quiet_since = quiet_since or time.time()
                if time.time() - quiet_since >= _EMBED_QUIET_SEC:
                    break
            else:
                quiet_since = None
            page.wait_for_timeout(1000)
        if embedded_signed_out(page, app):
            logger.warning("%s is still signed OUT — the saved session will not include it", app.name)
        else:
            logger.info("%s signed in — saving its session", app.name)


# How long to watch for the sign-in bounce, and how often to look. An SPA reads its
# stored token, calls the API, and only then redirects, so a single short sleep used
# to report "valid" for an already-expired session and the job failed on the gate a
# few seconds later. ``stored_token_expired`` below settles the common case offline,
# so this watch is only the generic backstop and stays short to keep preflight cheap.
_GATE_WATCH_MS = 8000
_GATE_POLL_MS = 500


def stored_token_expired(storage_state: str) -> bool:
    """True when the stored state provably holds an expired credential.

    Offline, app-agnostic pre-check: decode any JWT sitting in localStorage (bare,
    or inside a JSON blob like an OAuth token response) and look at its ``exp``. A
    positive is certain, so the caller can re-login without paying for a browser
    round-trip; a negative just means "not provably dead" and the browser check
    still decides.
    """
    import base64  # noqa: PLC0415
    import json  # noqa: PLC0415

    def _exp(token: str) -> int | None:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        try:
            pad = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(pad))
        except Exception:  # noqa: BLE001 - not a JWT after all
            return None
        exp = claims.get("exp") if isinstance(claims, dict) else None
        return int(exp) if isinstance(exp, (int, float)) else None

    def _tokens(value: Any) -> list[str]:
        if isinstance(value, str):
            out = [value] if value.count(".") == 2 else []
            if value.lstrip().startswith("{"):
                try:
                    out += _tokens(json.loads(value))
                except Exception:  # noqa: BLE001 - plain string, not JSON
                    pass
            return out
        if isinstance(value, dict):
            return [t for v in value.values() for t in _tokens(v)]
        return []

    try:
        state = json.loads(Path(storage_state).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - unreadable state: let the browser decide
        return False

    now = time.time() + 30  # clock skew / time-of-use margin
    for origin in state.get("origins", []) or []:
        for item in origin.get("localStorage", []) or []:
            for token in _tokens(item.get("value")):
                exp = _exp(token)
                if exp is not None and exp <= now:
                    logger.info(
                        "stored session holds a token that expired at %s",
                        time.strftime("%H:%M:%S", time.localtime(exp)),
                    )
                    return True
    return False


def session_is_valid(profile: ProjectProfile, storage_state: str, *, headless: bool = True) -> bool:
    """Open the app with the stored session; valid iff we are not bounced to the
    sign-in gate (profile.auth.sign_in_path).

    The gate is watched for a few seconds rather than sampled once: the redirect
    arrives after the app's own auth round-trip, well past load, and a single
    sample races it.
    """
    if profile.auth.sign_in_path and stored_token_expired(storage_state):
        return False

    sync_playwright = _import_playwright()
    gated = False
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        ctx = browser.new_context(storage_state=storage_state)
        page = ctx.new_page()
        try:
            page.goto(profile.route("/"), wait_until="domcontentloaded", timeout=30000)
            waited = 0
            while waited < _GATE_WATCH_MS:
                page.wait_for_timeout(_GATE_POLL_MS)
                waited += _GATE_POLL_MS
                if bool(profile.auth.sign_in_path) and profile.auth.sign_in_path in page.url:
                    gated = True
                    break
        except Exception as exc:  # noqa: BLE001 - unreachable app is not a session problem
            raise PlaywrightError(
                f"Could not reach {profile.base_url} to validate the session: "
                f"{str(exc).splitlines()[0]}"
            ) from exc
        finally:
            ctx.close()
            browser.close()
    return not gated


_SESSION_LOCK = threading.Lock()


def ensure_session(profile: ProjectProfile, *, headless: bool = True) -> str | None:
    """Return a storage-state path holding a VALID session, refreshing it via the
    profile's login recipe when missing or expired.

    This is the preflight every generate/record job runs, so the generator and
    the recorder never face a login form (the model must never type credentials).
    Serialised: parallel generations hitting an expired session log in once, not
    each over the others' storage-state file.
    """
    with _SESSION_LOCK:
        return _ensure_session(profile, headless=headless)


def _ensure_session(profile: ProjectProfile, *, headless: bool) -> str | None:
    if profile.auth.strategy != "storage_state":
        return profile.auth.storage_state
    ss = profile.auth.storage_state
    if not ss:
        raise PlaywrightError(
            f"Profile {profile.name!r} has no auth.storage_state path configured."
        )
    if Path(ss).exists() and session_is_valid(profile, ss, headless=headless):
        return ss

    if profile.auth.login_recipe is None:
        raise PlaywrightError(
            f"The session for {profile.name!r} is missing or expired and the profile has "
            "no auth.login_recipe to refresh it automatically.\n"
            f"Capture one manually:  demo-narrator demo-auth --project {profile.name} --show-browser"
        )
    logger.info("session for %s missing/expired — running the login recipe", profile.name)
    capture_session(profile, out_state=Path(ss), headless=headless)
    if not session_is_valid(profile, ss, headless=headless):
        raise PlaywrightError(
            "The login recipe completed but the app still shows its sign-in gate. "
            "Check E2E credentials in .env and that the recipe matches the current login page."
        )
    logger.info("session refreshed for %s", profile.name)
    return ss


def capture_session(
    profile: ProjectProfile, *, out_state: Path, headless: bool = True, timeout_ms: int = 45000
) -> Path:
    """Run the profile's login recipe and save an authenticated storageState."""
    recipe = profile.auth.login_recipe
    if recipe is None:
        raise PlaywrightError(
            f"Profile {profile.name!r} has no auth.login_recipe; cannot capture a session "
            "with credentials. Provide auth.storage_state instead."
        )
    creds = recipe.credentials_env
    if creds:
        for var in (creds.username, creds.password):
            if not os.environ.get(var):
                raise PlaywrightError(
                    f"Environment variable {var} is not set (needed for {profile.name!r} login). "
                    "Add it to your .env."
                )

    sync_playwright = _import_playwright()
    locale = profile.default_locale
    test_id_attr = profile.selectors.test_id_attribute
    out_state.parent.mkdir(parents=True, exist_ok=True)
    previous = read_state(out_state)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, args=_launch_args())
        ctx = browser.new_context(viewport={"width": 1280, "height": 720})
        ctx.set_default_timeout(timeout_ms)
        page = ctx.new_page()
        try:
            for st in recipe.steps:
                _run_step(page, profile, st, locale, test_id_attr, highlight=False)
                if st.settle_ms:
                    page.wait_for_timeout(st.settle_ms)
            page.wait_for_timeout(1500)
            ctx.storage_state(path=str(out_state))
        except Exception as exc:  # noqa: BLE001
            raise PlaywrightError(f"Login recipe failed: {exc}") from exc
        finally:
            ctx.close()
            browser.close()
    merge_preserved_state(previous, out_state)
    return out_state
