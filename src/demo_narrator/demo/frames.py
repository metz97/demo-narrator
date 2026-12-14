"""Embedded web apps: iframes, their sign-in pop-ups, and their session state.

A feature is often only half inside the app under demo — lca-tool embeds Chorus
(nimbus-app) in a cross-origin <iframe>, and that iframe signs itself in through
a ``window.open`` pop-up because an identity server can't be framed. Three things
follow, each handled here so the generator and the recorder share one behaviour:

- **Frames** — ``page.evaluate`` only sees the top document. Playwright reaches
  cross-origin frames over CDP, so every frame is enumerated and addressed by a
  CSS selector chain for its <iframe> element (what ``frame_locator`` takes).
- **Pop-ups** — a new window is either an embedded app's sign-in (left to finish
  on its own: with a live identity-server session it closes itself in seconds)
  or an ordinary new tab (closed, and reported, so the demo stays on one screen).
- **Session state** — embedded apps often keep their token in sessionStorage
  (oidc-client's default), which Playwright's storageState never saves. It is
  snapshotted to a sidecar next to the storage state and replayed into every new
  context by an init script, so the iframe opens signed in instead of popping a
  login window mid-recording.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .profile import EmbeddedApp, ProjectProfile

logger = logging.getLogger(__name__)

# A selector for an <iframe> element, from its own attributes, ranked by how
# stable they are across deploys. A `>> nth=` suffix keeps it unique when the
# same selector matches several frames.
_FRAME_SELECTOR_JS = r"""
(el, testAttr) => {
  const esc = (v) => String(v).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  const tag = el.tagName.toLowerCase();
  let sel = null;
  const tid = el.getAttribute(testAttr);
  if (tid) sel = `[${testAttr}="${esc(tid)}"]`;
  else if (el.getAttribute('title')) sel = `${tag}[title="${esc(el.getAttribute('title'))}"]`;
  else if (el.id) sel = `${tag}#${CSS.escape(el.id)}`;
  else if (el.getAttribute('name')) sel = `${tag}[name="${esc(el.getAttribute('name'))}"]`;
  else if (el.getAttribute('src')) {
    try { sel = `${tag}[src^="${esc(new URL(el.getAttribute('src'), location.href).origin)}"]`; }
    catch (e) { sel = tag; }
  } else sel = tag;
  const all = [...document.querySelectorAll(sel)];
  const r = el.getBoundingClientRect();
  return {
    selector: all.length > 1 ? `${sel} >> nth=${all.indexOf(el)}` : sel,
    title: el.getAttribute('title') || '',
    visible: r.width > 0 && r.height > 0,
  };
}
"""

# Sign-in pop-ups are recognised by URL when a profile doesn't list its IdP hosts.
_AUTH_URL_RE = re.compile(
    r"(/authori[sz]e|/oauth|/connect/|/login|/sign-?in|/signin|/openid|/saml|/adfs)", re.I
)
# The last hop of a sign-in: the IdP redirects the pop-up to the app's callback
# with the tokens in the URL, and that page closes the window.
_AUTH_CALLBACK_RE = re.compile(r"(callback|silent-renew|/authorize)", re.I)
_SESSION_SIDECAR_SUFFIX = ".session.json"


def safe_url(url: str) -> str:
    """origin + path only. Sign-in URLs carry tokens/codes in the query or fragment,
    which must never reach logs or model prompts."""
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}{p.path}" if p.netloc else url.split("?")[0].split("#")[0]


def frame_chains(page: Any, test_id_attr: str) -> list[dict[str, Any]]:
    """Every visible child frame of ``page`` as ``{frame, chain, title, url}``.

    ``chain`` is the list of <iframe> selectors from the top document inwards —
    exactly what a flow locator's ``frame`` key holds. Detached, blank and
    zero-size frames are skipped: they have nothing a viewer could see.
    """
    chains: dict[Any, list[str]] = {page.main_frame: []}
    out: list[dict[str, Any]] = []
    for frame in page.frames:
        if frame is page.main_frame:
            continue
        try:
            parent = frame.parent_frame
            if frame.is_detached() or parent not in chains:
                continue
            info = frame.frame_element().evaluate(_FRAME_SELECTOR_JS, test_id_attr)
        except Exception:  # noqa: BLE001 - frame navigated/detached mid-read
            continue
        if not info.get("visible") or frame.url in ("", "about:blank"):
            continue
        chain = [*chains[parent], info["selector"]]
        chains[frame] = chain
        out.append({"frame": frame, "chain": chain, "title": info.get("title", ""), "url": frame.url})
    return out


def embedded_app_for(profile: ProjectProfile, url: str, chain: list[str]) -> EmbeddedApp | None:
    """The profile's embedded app this frame belongs to (by origin or selector)."""
    origin = _origin(url)
    for app in profile.embedded_apps:
        if app.origin and _origin(app.origin) == origin:
            return app
        if app.frame and chain and chain[-1].split(" >> ")[0] == app.frame:
            return app
    return None


def _origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else ""


def is_auth_popup(profile: ProjectProfile, url: str) -> bool:
    """True when a pop-up URL is a sign-in page (an embedded app's IdP)."""
    host = urlparse(url).netloc
    if not host or host == urlparse(profile.base_url).netloc:
        return False
    for app in profile.embedded_apps:
        if any(h and (host == h or host.endswith("." + h)) for h in app.auth_hosts):
            return True
    parsed = urlparse(url)
    if _AUTH_CALLBACK_RE.search(parsed.path) or any(
        k in (parsed.fragment + "&" + parsed.query) for k in ("id_token=", "access_token=", "code=")
    ):
        return True
    return bool(_AUTH_URL_RE.search(parsed.path + "?" + parsed.query))


class PopupWatcher:
    """Collects windows a context opens and settles them between steps."""

    def __init__(
        self, ctx: Any, main_page: Any, profile: ProjectProfile, *, step_timeout_ms: int = 20000
    ) -> None:
        self.step_timeout_ms = step_timeout_ms  # the context's action timeout, restored after short waits
        self._main = main_page
        self._profile = profile
        self.profile = profile
        self._pending: list[Any] = []
        self.auth_blocked: str | None = None  # URL of a sign-in that needed a human
        self.sign_in_tries: dict[str, int] = {}  # auto sign-in attempts per embedded app this run
        ctx.on("page", self._on_page)

    def _on_page(self, page: Any) -> None:
        if page is not self._main:
            self._pending.append(page)

    def drain(self, *, auth_timeout_ms: int = 20000) -> list[str]:
        """Resolve every pop-up opened since the last call; returns notes for the
        model/log. Sign-in pop-ups get ``auth_timeout_ms`` to close by themselves
        (they do once the IdP session is live); anything still open is closed."""
        notes: list[str] = []
        while self._pending:
            pop = self._pending.pop(0)
            try:
                pop.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:  # noqa: BLE001 - closed already / slow IdP
                pass
            url = safe_url(pop.url)
            auth = is_auth_popup(self._profile, pop.url)
            if pop.is_closed():
                notes.append("A pop-up window opened and closed on its own (likely an embedded sign-in).")
                continue
            if auth:
                try:
                    pop.wait_for_event("close", timeout=auth_timeout_ms)
                    notes.append(
                        "An embedded app signed itself in through a pop-up window, which closed on its own."
                    )
                    logger.info("embedded sign-in pop-up completed: %s", urlparse(url).netloc)
                    continue
                except Exception:  # noqa: BLE001 - still on the IdP's login form
                    self.auth_blocked = url
                    notes.append(
                        f"An embedded app opened a sign-in pop-up ({urlparse(url).netloc}) that needs a "
                        "person to log in; it was closed, so that embedded app is NOT signed in and its "
                        "content is unavailable."
                    )
                    logger.warning("embedded sign-in pop-up needs a manual login: %s", url)
            else:
                notes.append(
                    f"That action opened a NEW browser tab at {url} — it is not part of the recording, "
                    "so it was closed. Demonstrate what the feature does on THIS page instead."
                )
                logger.info("closed non-auth pop-up %s", url)
            try:
                pop.close()
            except Exception:  # noqa: BLE001
                pass
        return notes


def session_sidecar(storage_state: str | Path) -> Path:
    p = Path(storage_state)
    return p.with_name(p.stem + _SESSION_SIDECAR_SUFFIX)


def restore_session_storage(ctx: Any, storage_state: str | None) -> None:
    """Replay snapshotted sessionStorage (embedded apps' tokens) into every page
    and frame of ``ctx``. Keys already set by the app are never overwritten."""
    if not storage_state:
        return
    path = session_sidecar(storage_state)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or not data:
        return
    ctx.add_init_script(
        script=(
            "(() => { const all = " + json.dumps(data) + "; const s = all[location.origin];"
            " if (!s) return; try { for (const [k, v] of Object.entries(s))"
            " if (sessionStorage.getItem(k) === null) sessionStorage.setItem(k, v); } catch (e) {} })();"
        )
    )


_SIDECAR_LOCK = threading.Lock()


def snapshot_session_storage(page: Any, profile: ProjectProfile, storage_state: str | None) -> None:
    """Save the sessionStorage of every embedded (non-app) frame on ``page``.

    Best-effort and merged by origin, so a run whose iframe never loaded keeps the
    previous snapshot. The app's own origin is left out: it persists through
    storageState, and replaying its transient keys could resurrect stale state.
    """
    if not storage_state:
        return
    app_origin = _origin(profile.base_url)
    fresh: dict[str, Any] = {}
    for frame in page.frames:
        try:
            origin, items = frame.evaluate(
                "() => [location.origin, Object.fromEntries(Object.entries(sessionStorage))]"
            )
        except Exception:  # noqa: BLE001 - detached/opaque frame
            continue
        if not items or origin in ("null", app_origin):
            continue
        fresh[origin] = items
    if not fresh:
        return
    path = session_sidecar(storage_state)
    # parallel generations share one sidecar: read-merge-write under a lock
    with _SIDECAR_LOCK:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data.update(fresh)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    logger.info("saved embedded-app sessionStorage for %s", ", ".join(sorted(data)))


def merge_preserved_state(previous: dict[str, Any] | None, out_state: Path) -> None:
    """Carry cookies/origins from the previous storage state into a fresh one.

    A login recipe re-signs into the app only; without this every refresh would
    drop the embedded app's identity-server cookies — the ones that let its
    sign-in pop-up complete silently — and force a manual login again.
    """
    if not previous:
        return
    try:
        fresh = json.loads(out_state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    now = time.time()
    have = {(c.get("name"), c.get("domain"), c.get("path")) for c in fresh.get("cookies", [])}
    kept = [
        c for c in previous.get("cookies", []) or []
        if (c.get("name"), c.get("domain"), c.get("path")) not in have
        and (c.get("expires", -1) in (-1, None) or c.get("expires", -1) > now)
    ]
    origins = {o.get("origin") for o in fresh.get("origins", [])}
    extra_origins = [o for o in previous.get("origins", []) or [] if o.get("origin") not in origins]
    if not kept and not extra_origins:
        return
    fresh["cookies"] = [*fresh.get("cookies", []), *kept]
    fresh["origins"] = [*fresh.get("origins", []), *extra_origins]
    out_state.write_text(json.dumps(fresh), encoding="utf-8")
    logger.info("preserved %d cookie(s) and %d origin(s) from the previous session", len(kept), len(extra_origins))


def read_state(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def embedded_signed_out(page: Any, app: EmbeddedApp) -> bool:
    """True while ``app``'s frame shows its signed-out marker (``signed_out_text``)."""
    if not (app.signed_out_text and app.frame):
        return False
    fl = page.frame_locator(app.frame)
    marker = fl.get_by_label(app.signed_out_text).or_(fl.get_by_text(app.signed_out_text))
    try:
        return marker.first.is_visible()
    except Exception:  # noqa: BLE001 - frame reloading
        return True


def embedded_frame_present(page: Any, app: EmbeddedApp) -> bool:
    """True once ``app``'s iframe is attached on ``page``."""
    want = _origin(app.origin) if app.origin else ""
    for frame in page.frames:
        if frame is page.main_frame:
            continue
        if want and _origin(frame.url) == want:
            return True
    if app.frame:
        try:
            return page.locator(app.frame).count() > 0
        except Exception:  # noqa: BLE001
            return False
    return False
