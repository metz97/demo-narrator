from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from demo_narrator.demo.frames import (
    embedded_app_for,
    is_auth_popup,
    merge_preserved_state,
    restore_session_storage,
    session_sidecar,
)
from demo_narrator.demo.generate import _format_capture, _format_elements, _suggest_locator
from demo_narrator.demo.models import Locator, Step
from demo_narrator.demo.profile import ProjectProfile
from demo_narrator.demo.runner import _resolve

_FRAME = 'iframe[title="Nimbus frame"]'


def _profile(**kw: Any) -> ProjectProfile:
    return ProjectProfile.model_validate({"name": "t", "base_url": "https://app.example.com", **kw})


def test_locator_frame_accepts_string_or_chain() -> None:
    assert Locator.model_validate({"text": "x", "frame": _FRAME}).frame_chain() == [_FRAME]
    assert Locator.model_validate({"text": "x", "frame": ["#a", "#b"]}).frame_chain() == ["#a", "#b"]
    assert Locator.model_validate({"text": "x"}).frame_chain() == []
    # frame scopes a strategy; it is not one
    step = Step.model_validate({"action": "click", "locator": {"role": "button", "name": "Go", "frame": _FRAME}})
    assert step.locator is not None and step.locator.role == "button"


class _Scope:
    """Records the Playwright calls _resolve makes."""

    def __init__(self, path: tuple[str, ...] = ()) -> None:
        self.path = path

    def frame_locator(self, sel: str) -> "_Scope":
        return _Scope((*self.path, f"frame({sel})"))

    def locator(self, css: str) -> "_Scope":
        return _Scope((*self.path, f"css({css})"))

    def nth(self, i: int) -> "_Scope":
        return _Scope((*self.path, f"nth({i})"))


def test_resolve_enters_nested_frames_before_locating() -> None:
    spec = Locator.model_validate({"css": "button", "nth": 1, "frame": ["#outer", "#inner"]})
    assert _resolve(_Scope(), spec, "data-testid").path == (
        "frame(#outer)", "frame(#inner)", "css(button)", "nth(1)",
    )


def test_suggest_locator_scopes_to_frame_and_uses_icon_css() -> None:
    e = {"role": "button", "name": "", "tag": "button", "css": 'button:has(svg[data-testid="MoreVertIcon"])',
         "frame": [_FRAME]}
    assert _suggest_locator(e) == {"css": 'button:has(svg[data-testid="MoreVertIcon"])', "frame": _FRAME}


def test_format_elements_uses_dom_index_for_css_and_testid() -> None:
    # The first kebab in the DOM is hidden and not listed: the listed one is DOM #1,
    # and a testid that is unique in the DOM gets no nth at all.
    els = [
        {"role": "button", "name": "", "tag": "button", "icon": "MoreVertIcon", "context": "Brick wall",
         "css": "button:has(x)", "cssIdx": 1, "cssCount": 2, "enabled": True},
        {"role": "div", "name": "Row", "testid": "row", "testidIdx": 0, "testidCount": 1, "enabled": True},
    ]
    listing = _format_elements(els)
    assert '[icon: MoreVertIcon] @ "Brick wall"' in listing
    assert '"nth":1' in listing.splitlines()[0]
    assert "nth" not in listing.splitlines()[1]


def test_format_capture_labels_frames_and_flags_empty_ones() -> None:
    groups = [
        {"label": None, "url": "https://app.example.com/a", "elements": []},
        {"label": "Chorus", "url": "https://chorus.example.com/x", "chain": [_FRAME],
         "description": "spec editor", "elements": []},
    ]
    text = _format_capture(groups)
    assert 'EMBEDDED FRAME "Chorus" — spec editor' in text
    assert "not signed in" in text


def test_embedded_app_matched_by_origin_or_frame_selector() -> None:
    prof = _profile(embedded_apps=[
        {"name": "Chorus", "origin": "https://chorus.example.com/"},
        {"name": "Other", "frame": "#viewer"},
    ])
    assert embedded_app_for(prof, "https://chorus.example.com/org/1", ["#x"]).name == "Chorus"  # type: ignore[union-attr]
    assert embedded_app_for(prof, "https://else.example.com/", ["#viewer >> nth=1"]).name == "Other"  # type: ignore[union-attr]
    assert embedded_app_for(prof, "https://else.example.com/", ["#nope"]) is None


def test_is_auth_popup() -> None:
    prof = _profile(embedded_apps=[{"name": "Chorus", "auth_hosts": ["id.example.org"]}])
    assert is_auth_popup(prof, "https://id.example.org/whatever")
    assert is_auth_popup(prof, "https://sso.other.com/connect/authorize?client_id=73")
    assert not is_auth_popup(prof, "https://chorus.example.com/org/1/spec/2")
    assert not is_auth_popup(prof, "https://app.example.com/login")  # the app itself, not a pop-up IdP


def test_merge_preserved_state_keeps_other_domains(tmp_path: Path) -> None:
    out = tmp_path / "core.json"
    out.write_text(json.dumps({
        "cookies": [{"name": "app", "domain": "app.example.com", "path": "/", "expires": -1}],
        "origins": [{"origin": "https://app.example.com", "localStorage": []}],
    }))
    previous = {
        "cookies": [
            {"name": "app", "domain": "app.example.com", "path": "/", "expires": -1},    # superseded
            {"name": "idsrv", "domain": "id.example.org", "path": "/", "expires": -1},   # kept
            {"name": "old", "domain": "id.example.org", "path": "/", "expires": 1},      # expired
        ],
        "origins": [{"origin": "https://chorus.example.com", "localStorage": [{"name": "k", "value": "v"}]}],
    }
    merge_preserved_state(previous, out)
    merged = json.loads(out.read_text())
    assert sorted(c["name"] for c in merged["cookies"]) == ["app", "idsrv"]
    assert {o["origin"] for o in merged["origins"]} == {"https://app.example.com", "https://chorus.example.com"}


def test_restore_session_storage_injects_saved_origins(tmp_path: Path) -> None:
    state = tmp_path / "core.json"
    assert session_sidecar(state) == tmp_path / "core.session.json"

    class Ctx:
        scripts: list[str] = []

        def add_init_script(self, script: str) -> None:
            self.scripts.append(script)

    ctx = Ctx()
    restore_session_storage(ctx, str(state))  # no sidecar yet: nothing injected
    assert ctx.scripts == []
    session_sidecar(state).write_text(json.dumps({"https://chorus.example.com": {"oidc.user": "t"}}))
    restore_session_storage(ctx, str(state))
    assert len(ctx.scripts) == 1 and '"oidc.user": "t"' in ctx.scripts[0]


def test_failure_reason_explains_playwright_timeouts() -> None:
    from demo_narrator.demo.generate import _failure_reason

    covered = Exception(
        "Locator.click: Timeout 10000ms exceeded.\nCall log:\n  - locator resolved to <button>\n"
        "  - <div class=\"MuiBackdrop-root\"></div> intercepts pointer events"
    )
    assert "covering it" in _failure_reason(covered)
    hidden = Exception("Locator.click: Timeout 10000ms exceeded.\n - resolved to <a>\n - element is not visible")
    assert "hidden" in _failure_reason(hidden)
    gone = Exception("Locator.click: Timeout 10000ms exceeded.\nCall log:\n  - waiting for get_by_role('x')")
    assert "matches that locator" in _failure_reason(gone)


def test_popup_urls_are_redacted_and_callbacks_count_as_sign_in() -> None:
    from demo_narrator.demo.frames import safe_url

    url = "https://chorus.example.com/popup-callback.html#id_token=SECRET&access_token=SECRET"
    assert safe_url(url) == "https://chorus.example.com/popup-callback.html"
    assert is_auth_popup(_profile(), url)
    assert "SECRET" not in safe_url("https://id.example.org/login?code=SECRET")
