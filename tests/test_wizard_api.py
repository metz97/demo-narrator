"""Endpoints the run wizard depends on: server meta, the enriched flow list,
and the render estimate that step 4 shows before you spend a render."""

from __future__ import annotations

from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from demo_narrator.config import AppConfig, Secrets  # noqa: E402
from demo_narrator.server.app import create_app  # noqa: E402
from demo_narrator.server.db import Database  # noqa: E402

_FLOW = {
    "version": 3,
    "name": "task-1-generated",
    "title": "Copy & paste carbon assessments",
    "project": "test-app",
    "viewport": {"width": 1280, "height": 720},
    "beats": [
        {
            "task": 1,
            "title": "Copy & paste",
            "steps": [
                {"action": "goto", "path": "/projects/overview", "say": "Here is the overview.",
                 "settle_ms": 500},
                {"action": "wait_for", "locator": {"text": "Total A1-A3"}},
                {"action": "click", "locator": {"role": "button", "name": "Copy"},
                 "say": "Copy the whole sub-tree.", "min_duration_sec": 3.0},
                {"action": "dwell", "min_duration_sec": 2.0, "pacing": "fixed"},
            ],
        }
    ],
}


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "test-app.yaml").write_text(
        "name: test-app\nbase_url: http://localhost:1\ndefault_locale: en\n", encoding="utf-8"
    )
    import yaml

    flows = profiles / "test-app" / "flows"
    flows.mkdir(parents=True)
    (flows / "task-1-generated.demoflow.yaml").write_text(yaml.safe_dump(_FLOW), encoding="utf-8")
    (flows / "broken.demoflow.yaml").write_text("name: broken\nbeats: nope\n", encoding="utf-8")

    cfg = AppConfig(workspace_root=str(tmp_path))
    return TestClient(create_app(cfg, Secrets(), Database(tmp_path / "server.db")))


def test_meta_reports_the_configured_engines(client: TestClient) -> None:
    meta = client.get("/api/meta").json()
    assert meta["claude_mode"] in ("agent_sdk", "api_key")
    assert meta["tts_provider"] in ("kokoro", "elevenlabs")


def test_projects_carry_what_the_cards_render(client: TestClient) -> None:
    p = client.get("/api/projects").json()[0]
    assert p["name"] == "test-app"
    assert p["locale"] == "en"
    assert p["tracker"] is False and p["tracker_label"] is None
    assert p["flows"] == 2


def test_flow_list_is_rich_enough_for_the_cards(client: TestClient) -> None:
    flows = {f["name"]: f for f in client.get("/api/projects/test-app/flows").json()}

    good = flows["task-1-generated"]
    assert good["beats"] == 1
    assert good["steps"] == 4
    assert good["narrated"] == 2
    assert good["words"] == 8
    assert good["version"] == 3
    assert good["viewport"] == "1280x720"
    assert good["tasks"] == [1]
    # The preview is what the beat chips show, in order.
    assert [s["action"] for s in good["step_preview"]][:2] == ["goto", "wait_for"]
    assert good["step_preview"][0]["summary"] == "/projects/overview"
    assert good["step_preview"][2]["summary"] == 'role=button "Copy"'


def test_a_broken_flow_reports_why_instead_of_vanishing(client: TestClient) -> None:
    flows = {f["name"]: f for f in client.get("/api/projects/test-app/flows").json()}
    assert "error" in flows["broken"]
    assert "steps" not in flows["broken"]


def test_estimate_sums_narration_and_bookends(client: TestClient) -> None:
    est = client.get(
        "/api/projects/test-app/estimate", params={"flows": ["task-1-generated"]}
    ).json()
    assert est["steps"] == 4
    assert est["narrated_steps"] == 2
    assert est["words"] == 8
    assert est["bookend_sec"] == 8.0
    assert est["flows"][0]["beats"] == 1
    # 4 words at 2.3 w/s = 1.74s, +0.5s settle; the next 4 words -> 1.74s but the
    # 3.0s floor wins; the fixed-pacing dwell contributes its 2.0s. Plus bookends.
    assert est["seconds"] == pytest.approx(2.24 + 3.0 + 2.0 + 8.0, abs=0.05)


def test_estimate_can_drop_the_bookends(client: TestClient) -> None:
    est = client.get(
        "/api/projects/test-app/estimate",
        params={"flows": ["task-1-generated"], "bookends": False},
    ).json()
    assert est["bookend_sec"] == 0.0
    assert est["seconds"] == pytest.approx(7.24, abs=0.05)


def test_estimate_needs_at_least_one_flow(client: TestClient) -> None:
    assert client.get("/api/projects/test-app/estimate").status_code == 422


def test_estimate_rejects_an_unknown_flow(client: TestClient) -> None:
    res = client.get("/api/projects/test-app/estimate", params={"flows": ["ghost"]})
    assert res.status_code == 404


def test_estimate_surfaces_an_invalid_flow(client: TestClient) -> None:
    res = client.get("/api/projects/test-app/estimate", params={"flows": ["broken"]})
    assert res.status_code == 422


def test_say_preview_rejects_empty_and_overlong_text(client: TestClient) -> None:
    base = "/api/projects/test-app/say/preview"
    assert client.post(base, json={"text": "   "}).status_code == 422
    assert client.post(base, json={"text": "x" * 801}).status_code == 422


def test_regenerate_say_validates_the_submitted_flow(client: TestClient) -> None:
    res = client.post(
        "/api/projects/test-app/flows/task-1-generated/regenerate-say",
        json={"flow": {"name": "x", "project": "p", "beats": "nope"}},
    )
    assert res.status_code == 422


# -- tracker pickers: team + sprint -----------------------------------------


@pytest.fixture()
def tracker_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, list]:
    """A project with an issue_tracker, and a recorder for the team passed in."""
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "test-app.yaml").write_text(
        "name: test-app\nbase_url: http://localhost:1\ndefault_locale: en\n"
        "issue_tracker:\n  provider: azure_devops\n"
        "  organization: https://dev.azure.com/acme\n  project: Cirrus\n  team: LCA\n",
        encoding="utf-8",
    )

    from demo_narrator.trackers.azure_devops import Sprint, Team, WorkItemSummary

    calls: list = []

    class _FakeTracker:
        def list_teams(self):
            return [Team(id="1", name="LCA", description="LCA dev"),
                    Team(id="2", name="Giraffes", description="")]

        def list_sprints(self):
            return [Sprint(id="a", name="Sprint 174", path="Cirrus\\Sprint 174", timeframe="current")]

        def list_work_items(self, sprint):
            return [WorkItemSummary(id=1, title="Copy", state="Done", work_item_type="PBI",
                                    iteration_path="Cirrus\\Sprint 174")]

    def _fake_factory(profile, *, pat=None, team=None):
        calls.append(team)
        return _FakeTracker()

    monkeypatch.setattr("demo_narrator.trackers.tracker_from_profile", _fake_factory)
    cfg = AppConfig(workspace_root=str(tmp_path))
    return TestClient(create_app(cfg, Secrets(), Database(tmp_path / "server.db"))), calls


def test_teams_endpoint_flags_the_profile_team(tracker_client: tuple[TestClient, list]) -> None:
    client, _ = tracker_client
    teams = client.get("/api/projects/test-app/teams").json()
    assert [t["name"] for t in teams] == ["LCA", "Giraffes"]
    assert [t["default"] for t in teams] == [True, False]
    assert teams[0]["description"] == "LCA dev"


def test_sprints_and_work_items_pass_the_selected_team(
    tracker_client: tuple[TestClient, list],
) -> None:
    client, calls = tracker_client
    client.get("/api/projects/test-app/teams")           # team listing uses the profile's team
    client.get("/api/projects/test-app/sprints?team=Giraffes")
    client.get("/api/projects/test-app/sprints/Sprint%20174/work-items?team=Giraffes")
    assert calls == [None, "Giraffes", "Giraffes"]


def test_omitted_team_falls_back_to_the_profile(tracker_client: tuple[TestClient, list]) -> None:
    client, calls = tracker_client
    client.get("/api/projects/test-app/sprints")
    client.get("/api/projects/test-app/sprints?team=")
    # None = "use the profile's team"; "" = "project default, no team scoping"
    assert calls == [None, ""]


# -- asset cache-busting -----------------------------------------------------


def test_index_stamps_assets_and_forbids_caching(client: TestClient) -> None:
    """Without this, browsers keep running an old app.js after an edit."""
    res = client.get("/")
    assert "no-store" in res.headers["cache-control"]
    body = res.text
    assert 'src="/static/app.js?v=' in body
    assert 'href="/static/style.css?v=' in body
    assert 'src="/static/app.js"' not in body  # no unstamped ref left behind


def test_asset_stamp_changes_when_the_file_changes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import re as _re

    from demo_narrator.server import app as server_app

    stamp = lambda: _re.search(r"app\.js\?v=(\d+)", client.get("/").text).group(1)
    before = stamp()
    real_stat = Path.stat

    def newer(self, *a, **kw):  # bump app.js's mtime by a day
        st = real_stat(self, *a, **kw)
        if self.name == "app.js":
            return type("S", (), {"st_mtime": st.st_mtime + 86400})()
        return st

    monkeypatch.setattr(server_app.Path, "stat", newer)
    assert stamp() != before


def test_unknown_asset_ref_is_left_alone() -> None:
    from demo_narrator.server.app import _stamp_assets

    html = '<script src="/static/nope.js"></script>'
    assert _stamp_assets(html) == html


def test_estimate_times_a_scripts_own_opening_and_wrap_up(client: TestClient, tmp_path: Path) -> None:
    import yaml

    scripted = {**_FLOW, "name": "scripted", "intro_say": " ".join(["word"] * 23), "outro_say": ""}
    flows = tmp_path / "profiles" / "test-app" / "flows"
    (flows / "scripted.demoflow.yaml").write_text(yaml.safe_dump(scripted), encoding="utf-8")
    est = client.get("/api/projects/test-app/estimate", params={"flows": ["scripted"]}).json()
    # 23 words at 2.3 w/s + the 1s card pad; an empty wrap-up is a 2.5s silent card
    assert est["bookend_sec"] == pytest.approx(11.0 + 2.5, abs=0.05)


def test_script_parse_previews_the_beats(client: TestClient) -> None:
    text = "## Intro\nHello.\n\n## 2. Tile *(#6 – 97481)*\n*[open it]*\nLook.\n"
    body = client.post("/api/projects/test-app/script/parse", json={"text": text}).json()
    assert body["intro"] == "Hello."
    assert body["sections"] == [
        {"number": 2, "title": "Tile", "task": 97481, "directions": ["open it"], "cues": ["Look."]}
    ]
    bad = client.post("/api/projects/test-app/script/parse", json={"text": "no sections"})
    assert bad.status_code == 422


def test_generate_script_queues_one_job_and_rejects_bad_scripts(client: TestClient) -> None:
    ok = client.post(
        "/api/projects/test-app/generate-script",
        json={"script": "## A\n*[do]*\nSay.\n", "name": "my demo!"},
    ).json()
    assert ok["flow"] == "my-demo"
    job = client.get(f"/api/jobs/{ok['job']}").json()
    assert job["kind"] == "generate_script"
    bad = client.post(
        "/api/projects/test-app/generate-script", json={"script": "## A\nOnly talk.\n", "name": "x"}
    )
    assert bad.status_code == 422


def test_generate_script_can_queue_the_video_render_too(client: TestClient) -> None:
    ok = client.post(
        "/api/projects/test-app/generate-script",
        json={"script": "## A\n*[do]*\nSay.\n", "name": "demo", "parallel": 6,
              "render": {"sprint": 180, "captions": False}},
    ).json()
    params = client.get(f"/api/jobs/{ok['job']}").json()["params"]
    assert params["parallel"] == 6
    assert params["render"] == {"sprint": 180, "captions": False, "bookends": True, "provider": None}
    too_many = client.post(
        "/api/projects/test-app/generate-script",
        json={"script": "## A\n*[do]*\nSay.\n", "name": "demo", "parallel": 20},
    )
    assert too_many.status_code == 422


def test_script_job_renders_the_flow_it_generated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from demo_narrator.demo import runner, script as script_mod
    from demo_narrator.demo.models import Beat, FlowSpec, Step
    from demo_narrator.server import jobs

    seen: dict[str, object] = {}

    def fake_generate(profile, script, backend, **kw):  # type: ignore[no-untyped-def]
        seen["parallel"] = kw["parallel"]
        flow = FlowSpec(name=kw["name"], project="test-app", beats=[Beat(steps=[Step(action="dwell")])])
        return flow, kw["flows_dir"] / f"{kw['name']}.demoflow.yaml"

    def fake_render(ctx, profile, flow, opts):  # type: ignore[no-untyped-def]
        seen["rendered"], seen["opts"] = flow.name, opts
        return {"render_id": 7, "duration_sec": 600.0}

    monkeypatch.setattr(script_mod, "generate_script_flow", fake_generate)
    monkeypatch.setattr(runner, "ensure_session", lambda profile: None)
    monkeypatch.setattr(jobs, "_render_flow", fake_render)
    monkeypatch.setattr("demo_narrator.demo.decision.create_decision_backend", lambda c, s: None)

    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "test-app.yaml").write_text("name: test-app\nbase_url: http://localhost:1\n", encoding="utf-8")
    db = Database(tmp_path / "server.db")
    job = db.create_job("generate_script", {
        "project": "test-app", "name": "demo", "script": "## A\n*[do]*\nSay.\n",
        "parallel": 3, "render": {"captions": False},
    })
    ctx = jobs.JobContext(job, db, AppConfig(workspace_root=str(tmp_path)), Secrets())
    result = jobs._handle_generate_script(ctx)
    assert seen == {"parallel": 3, "rendered": "demo", "opts": {"captions": False}}
    assert result["render_id"] == 7 and result["flow"] == "demo"
    assert (profiles / "test-app" / "scripts" / "demo.md").exists()  # the script is kept for reruns


def test_retrying_a_script_job_resumes_instead_of_starting_over(client: TestClient, tmp_path: Path) -> None:
    job = client.post(
        "/api/projects/test-app/generate-script", json={"script": "## A\n*[do]*\nSay.\n", "name": "d"}
    ).json()["job"]
    Database(tmp_path / "server.db").finish_job(job, error="Claude error: You've hit your session limit")
    retried = client.post(f"/api/jobs/{job}/retry").json()["job"]
    new = client.get(f"/api/jobs/{retried}").json()
    assert new["kind"] == "generate_script" and new["params"]["resume"] is True
