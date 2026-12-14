"""ensure_session: the preflight that keeps jobs off the sign-in page."""

from __future__ import annotations

from pathlib import Path

import pytest

from demo_narrator.demo import runner
from demo_narrator.demo.models import Step
from demo_narrator.demo.profile import AuthConfig, LoginRecipe, ProjectProfile
from demo_narrator.errors import PlaywrightError


def _profile(tmp_path: Path, *, with_recipe: bool) -> ProjectProfile:
    recipe = LoginRecipe(steps=[Step(action="goto", path="/sign-in")]) if with_recipe else None
    return ProjectProfile(
        name="app",
        base_url="http://localhost:1",
        auth=AuthConfig(
            strategy="storage_state",
            storage_state=str(tmp_path / "state.json"),
            login_recipe=recipe,
        ),
    )


def test_valid_session_passes_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _profile(tmp_path, with_recipe=False)
    Path(prof.auth.storage_state).write_text("{}", encoding="utf-8")  # type: ignore[arg-type]
    monkeypatch.setattr(runner, "session_is_valid", lambda *a, **k: True)
    assert runner.ensure_session(prof) == prof.auth.storage_state


def test_expired_without_recipe_raises_actionable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _profile(tmp_path, with_recipe=False)
    Path(prof.auth.storage_state).write_text("{}", encoding="utf-8")  # type: ignore[arg-type]
    monkeypatch.setattr(runner, "session_is_valid", lambda *a, **k: False)
    with pytest.raises(PlaywrightError, match="demo-auth"):
        runner.ensure_session(prof)


def test_expired_with_recipe_auto_refreshes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _profile(tmp_path, with_recipe=True)
    Path(prof.auth.storage_state).write_text("{}", encoding="utf-8")  # type: ignore[arg-type]
    calls = {"capture": 0, "checks": 0}

    def fake_valid(*a: object, **k: object) -> bool:
        calls["checks"] += 1
        return calls["checks"] > 1  # invalid first, valid after the refresh

    monkeypatch.setattr(runner, "session_is_valid", fake_valid)
    monkeypatch.setattr(
        runner, "capture_session",
        lambda *a, **k: calls.__setitem__("capture", calls["capture"] + 1),
    )
    assert runner.ensure_session(prof) == prof.auth.storage_state
    assert calls["capture"] == 1


def test_missing_file_with_recipe_refreshes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _profile(tmp_path, with_recipe=True)  # state file never created
    monkeypatch.setattr(runner, "session_is_valid", lambda *a, **k: True)
    captured = []
    monkeypatch.setattr(runner, "capture_session", lambda *a, **k: captured.append(1))
    assert runner.ensure_session(prof) == prof.auth.storage_state
    assert captured == [1]


def test_recipe_that_does_not_fix_gate_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _profile(tmp_path, with_recipe=True)
    monkeypatch.setattr(runner, "session_is_valid", lambda *a, **k: False)
    monkeypatch.setattr(runner, "capture_session", lambda *a, **k: None)
    with pytest.raises(PlaywrightError, match="still shows its sign-in gate"):
        runner.ensure_session(prof)


def test_non_storage_strategies_untouched(tmp_path: Path) -> None:
    prof = ProjectProfile(name="x", base_url="http://h", auth=AuthConfig(strategy="none"))
    assert runner.ensure_session(prof) is None


def test_goto_url_normalization() -> None:
    prof = ProjectProfile(
        name="x", base_url="http://localhost:4200", route_prefix="/{locale}", default_locale="en"
    )
    # documented convention: locale-free path
    assert runner.goto_url(prof, "/search?search=door", "en") == "http://localhost:4200/en/search?search=door"
    # model copied the locale prefix from a hint URL — must NOT double it
    assert runner.goto_url(prof, "/en/search/objects?search=door", "en") == (
        "http://localhost:4200/en/search/objects?search=door"
    )
    # full URLs pass through verbatim
    assert runner.goto_url(prof, "http://localhost:4200/en/search?search=door", "en") == (
        "http://localhost:4200/en/search?search=door"
    )
    # a path merely STARTING with the locale letters is not a prefix match
    assert runner.goto_url(prof, "/enterprise", "en") == "http://localhost:4200/en/enterprise"
    # bare prefix collapses to the app root
    assert runner.goto_url(prof, "/en", "en") == "http://localhost:4200/en/"


def test_looks_signed_in_gate_detection() -> None:
    prof = ProjectProfile(name="x", base_url="http://localhost:4200")
    ok = runner._looks_signed_in
    assert ok(prof, "http://localhost:4200/en/projects") is True
    assert ok(prof, "http://localhost:4200/sign-in") is False            # the gate
    assert ok(prof, "http://localhost:4200/en/callback?code=1") is False  # OAuth bounce
    assert ok(prof, "https://auth.staging.se.hubexo.dev/login?x=1") is False  # external IdP



def _jwt(exp: int) -> str:
    """A signature-free JWT — stored_token_expired only reads the claims."""
    import base64
    import json

    def seg(obj: dict) -> str:
        raw = base64.urlsafe_b64encode(json.dumps(obj).encode()).decode()
        return raw.rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg({'exp': exp})}.sig"


def _state(tmp_path: Path, value: str) -> str:
    import json

    p = tmp_path / "state.json"
    p.write_text(
        json.dumps({"origins": [{"origin": "http://app", "localStorage": [
            {"name": "oauth_token", "value": value}]}]}),
        encoding="utf-8",
    )
    return str(p)


def test_stored_token_expired_detects_dead_credentials(tmp_path: Path) -> None:
    import json
    import time

    now = int(time.time())
    # bare JWT
    assert runner.stored_token_expired(_state(tmp_path, _jwt(now - 60))) is True
    assert runner.stored_token_expired(_state(tmp_path, _jwt(now + 3600))) is False
    # JWT nested in an OAuth token response, which is how SPAs actually store it
    blob = json.dumps({"access_token": _jwt(now - 60), "token_type": "Bearer"})
    assert runner.stored_token_expired(_state(tmp_path, blob)) is True
    blob = json.dumps({"access_token": _jwt(now + 3600), "token_type": "Bearer"})
    assert runner.stored_token_expired(_state(tmp_path, blob)) is False


def test_stored_token_expired_is_silent_on_junk(tmp_path: Path) -> None:
    """Unreadable or token-free state is "not provably dead" — the browser decides."""
    assert runner.stored_token_expired(str(tmp_path / "missing.json")) is False
    assert runner.stored_token_expired(_state(tmp_path, "not-a-token")) is False
    assert runner.stored_token_expired(_state(tmp_path, "a.b.c")) is False


def test_expired_token_refreshes_without_opening_a_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expired token short-circuits session_is_valid: no Playwright launch needed
    to know the session is dead."""
    import time

    prof = _profile(tmp_path, with_recipe=False)
    Path(prof.auth.storage_state).write_text(  # type: ignore[arg-type]
        _state_json(_jwt(int(time.time()) - 60)), encoding="utf-8"
    )
    monkeypatch.setattr(
        runner, "_import_playwright",
        lambda: pytest.fail("session_is_valid must not launch a browser for a dead token"),
    )
    assert runner.session_is_valid(prof, str(prof.auth.storage_state)) is False


def _state_json(value: str) -> str:
    import json

    return json.dumps({"origins": [{"origin": "http://app", "localStorage": [
        {"name": "oauth_token", "value": value}]}]})
