"""REST Azure DevOps tracker (mocked httpx)."""

from __future__ import annotations

import base64
from typing import Any

import pytest

from demo_narrator.errors import ContextError
from demo_narrator.trackers.azure_devops import (
    AzureDevOpsTracker,
    Sprint,
    tracker_from_profile,
)


class _Resp:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or (str(payload) if payload else "")

    def json(self) -> Any:
        return self._payload


class _FakeHttp:
    """Answers by URL, so tests do not depend on the order in which the tracker
    makes its internal calls (team fields, backlog config, WIQL, fields)."""

    def __init__(self, routes: dict[str, _Resp]) -> None:
        self.routes = dict(routes)
        self.calls: list[tuple[str, str, Any]] = []

    def request(self, method: str, url: str, headers: Any = None, json: Any = None) -> _Resp:
        self.calls.append((method, url, json))
        self.last_headers = headers
        for fragment, resp in self.routes.items():
            if fragment in url:
                return resp
        raise AssertionError(f"unstubbed request: {url}")

    def query(self) -> str:
        """The WIQL text the tracker sent."""
        return next(body["query"] for _m, url, body in self.calls if "wiql" in url)

    def hits(self, fragment: str) -> int:
        return sum(fragment in url for _m, url, _b in self.calls)


# Defaults that keep a test focused on the one thing it is asserting.
_ANY_TEAM_FIELDS = "teamfieldvalues"
_ANY_BACKLOG = "backlogconfiguration"


def _tracker(routes: dict[str, _Resp], team: str = "LCA") -> tuple[AzureDevOpsTracker, _FakeHttp]:
    http = _FakeHttp(routes)
    t = AzureDevOpsTracker("thenbs", "Cirrus", team, pat="secret-pat", http=http)  # type: ignore[arg-type]
    return t, http


def _work_item_routes(
    wiql: Any = None, fields: Any = None, **overrides: _Resp
) -> dict[str, _Resp]:
    """The four calls a work-item listing makes, with sensible defaults."""
    routes = {
        _ANY_TEAM_FIELDS: _team_fields(("Cirrus\\Delivery\\LCA", False)),
        _ANY_BACKLOG: _backlog_cfg("Product Backlog Item", "Bug"),
        "wiql": _Resp(200, wiql if wiql is not None else {"workItems": []}),
        "workitems?ids": _Resp(200, fields if fields is not None else {"value": []}),
    }
    routes.update(overrides)
    return routes


def _team_fields(*values: tuple[str, bool], field: str = "System.AreaPath") -> _Resp:
    """A teamfieldvalues response — fetched once before the first work-item WIQL."""
    return _Resp(200, {
        "field": {"referenceName": field},
        "values": [{"value": v, "includeChildren": kids} for v, kids in values],
    })


def _backlog_cfg(*types: str) -> _Resp:
    """A backlogconfiguration response naming the requirement-level types."""
    return _Resp(200, {"requirementBacklog": {"workItemTypes": [{"name": t} for t in types]}})


def test_org_name_normalized_and_pat_basic_auth() -> None:
    t, http = _tracker({"iterations": _Resp(200, {"value": []})})
    t.list_sprints()
    method, url, _ = http.calls[0]
    assert url.startswith("https://dev.azure.com/thenbs/Cirrus/LCA/_apis/work/teamsettings/iterations")
    expected = base64.b64encode(b":secret-pat").decode()
    assert http.last_headers["Authorization"] == f"Basic {expected}"


def test_list_sprints_parses_iterations() -> None:
    payload = {
        "value": [
            {"id": "abc", "name": "Sprint 174", "path": "Cirrus\\Sprint 174",
             "attributes": {"timeFrame": "current"}},
            {"id": "def", "name": "Sprint 175", "path": "Cirrus\\Sprint 175", "attributes": {}},
        ]
    }
    t, _ = _tracker({"iterations": _Resp(200, payload)})
    sprints = t.list_sprints()
    assert [s.name for s in sprints] == ["Sprint 174", "Sprint 175"]
    assert sprints[0].timeframe == "current"
    assert sprints[1].timeframe is None


def test_list_work_items_wiql_then_fields() -> None:
    wiql = {"workItems": [{"id": 90396}, {"id": 92191}]}
    fields = {
        "value": [
            {"id": 90396, "fields": {"System.Title": "Copy object", "System.State": "Done",
                                     "System.WorkItemType": "PBI", "System.IterationPath": "Cirrus\\Sprint 174"}},
            {"id": 92191, "fields": {"System.Title": "Overrides", "System.State": "Done",
                                     "System.WorkItemType": "PBI", "System.IterationPath": "Cirrus\\Sprint 174"}},
        ]
    }
    t, http = _tracker(_work_item_routes(wiql, fields))
    items = t.list_work_items(Sprint(id="x", name="Sprint 174", path="Cirrus\\Sprint 174", timeframe=None))
    assert [i.id for i in items] == [90396, 92191]
    # tree fields only allow =/UNDER in WIQL
    assert "[System.IterationPath] UNDER 'Cirrus\\Sprint 174'" in http.query()
    assert items[0].title == "Copy object"


def test_list_work_items_empty_sprint() -> None:
    t, _ = _tracker(_work_item_routes())
    sprint = Sprint(id="x", name="Sprint 999", path="Cirrus\\Sprint 999", timeframe=None)
    assert t.list_work_items(sprint) == []


def test_string_sprint_resolved_via_iterations() -> None:
    iterations = {"value": [
        {"id": "a", "name": "Sprint 174", "path": "Cirrus\\Sprint 174", "attributes": {}},
    ]}
    t, http = _tracker(_work_item_routes(iterations=_Resp(200, iterations)))
    assert t.list_work_items("sprint 174") == []
    assert "UNDER 'Cirrus\\Sprint 174'" in http.query()


def test_work_items_scoped_to_team_area_path() -> None:
    """An iteration is shared by every team in the project, so the WIQL must also
    filter on the team's area paths — otherwise a sprint lists the whole project."""
    t, http = _tracker(_work_item_routes())
    t.list_work_items(Sprint(id="x", name="Sprint 174", path="Cirrus\\Sprint 174", timeframe=None))
    assert any(
        url.endswith("/Cirrus/LCA/_apis/work/teamsettings/teamfieldvalues?api-version=7.1")
        for _m, url, _b in http.calls
    )
    assert "([System.AreaPath] = 'Cirrus\\Delivery\\LCA')" in http.query()


def test_team_area_path_include_children_uses_under() -> None:
    t, http = _tracker(_work_item_routes(**{
        _ANY_TEAM_FIELDS: _team_fields(
            ("Cirrus\\Delivery\\LCA", True), ("Cirrus\\Design UX", False)
        ),
    }))
    t.list_work_items(Sprint(id="x", name="Sprint 174", path="Cirrus\\Sprint 174", timeframe=None))
    assert (
        "([System.AreaPath] UNDER 'Cirrus\\Delivery\\LCA' "
        "OR [System.AreaPath] = 'Cirrus\\Design UX')"
    ) in http.query()


def test_team_scope_and_backlog_types_fetched_once_and_reused() -> None:
    t, http = _tracker(_work_item_routes())
    t.list_work_items(Sprint(id="x", name="Sprint 174", path="Cirrus\\Sprint 174", timeframe=None))
    t.list_work_items(Sprint(id="y", name="Sprint 175", path="Cirrus\\Sprint 175", timeframe=None))
    assert http.hits("teamfieldvalues") == 1
    assert http.hits("backlogconfiguration") == 1
    assert http.hits("wiql") == 2


def test_no_team_configured_skips_area_filter() -> None:
    t, http = _tracker(_work_item_routes(), team="")
    t.list_work_items(Sprint(id="x", name="Sprint 174", path="Cirrus\\Sprint 174", timeframe=None))
    assert "AreaPath" not in http.query()
    assert http.hits("teamfieldvalues") == 0
    # backlog types still apply - they come from the project default team
    assert "[System.WorkItemType] IN" in http.query()


def test_team_field_lookup_failure_falls_back_to_unscoped() -> None:
    """A missing/forbidden team-field endpoint should over-report, not break listing."""
    t, http = _tracker(_work_item_routes(**{_ANY_TEAM_FIELDS: _Resp(404, {}, text="not found")}))
    assert t.list_work_items(Sprint(id="x", name="S", path="Cirrus\\S", timeframe=None)) == []
    assert "AreaPath" not in http.query()


def test_unknown_string_sprint_raises() -> None:
    t, _ = _tracker({"iterations": _Resp(200, {"value": []})})
    with pytest.raises(ContextError, match="No sprint matching"):
        t.list_work_items("Sprint 999")


def test_auth_failure_raises_context_error() -> None:
    t, _ = _tracker({"iterations": _Resp(401)})
    with pytest.raises(ContextError, match="rejected"):
        t.list_sprints()


def test_work_item_text_formats_markdown() -> None:
    item = {
        "id": 90396,
        "fields": {
            "System.Title": "Copy and paste an object",
            "System.WorkItemType": "Product Backlog Item",
            "System.State": "Done",
            "System.Description": "<p>Copy objects <b>between</b> assessments</p>",
        },
    }
    t, _ = _tracker({"workitems/90396": _Resp(200, item)})
    text = t.work_item_text(90396)
    assert "Copy and paste an object" in text
    assert "Copy objects between assessments" in text  # HTML stripped
    assert "<p>" not in text


def test_missing_org_rejected() -> None:
    with pytest.raises(ContextError):
        AzureDevOpsTracker("", "Cirrus")


def test_list_teams_parsed_and_sorted() -> None:
    payload = {"value": [
        {"id": "2", "name": "Magpies", "description": "Source dev"},
        {"id": "1", "name": "LCA", "description": "LCA dev"},
        {"id": "3", "name": "design ux", "description": None},
        {"id": "4", "name": "", "description": "unnamed teams are skipped"},
    ]}
    t, http = _tracker({"/teams": _Resp(200, payload)})
    teams = t.list_teams()
    assert [x.name for x in teams] == ["design ux", "LCA", "Magpies"]
    assert teams[0].description == ""  # null description normalises to empty
    assert http.calls[0][1].endswith("/_apis/projects/Cirrus/teams?api-version=7.1")


class _Profile:
    class issue_tracker:  # noqa: N801 - mirrors the profile attribute name
        provider = "azure_devops"
        organization = "https://dev.azure.com/thenbs"
        project = "Cirrus"
        team = "LCA"
        pat_env = "TEST_ADO_PAT_UNSET"


def test_tracker_from_profile_uses_profile_team_by_default() -> None:
    assert tracker_from_profile(_Profile(), pat="p")._team == "LCA"


def test_tracker_from_profile_team_override() -> None:
    """The UI team picker browses another team without editing the profile."""
    assert tracker_from_profile(_Profile(), pat="p", team="Giraffes")._team == "Giraffes"


def test_tracker_from_profile_empty_team_means_project_default() -> None:
    """An explicit empty team is not the same as omitting it — it drops the
    team scoping entirely rather than falling back to the profile's team."""
    t = tracker_from_profile(_Profile(), pat="p", team="")
    assert t._team == ""
    assert t._team_scope() is None


def test_work_items_limited_to_backlog_level_types() -> None:
    """A sprint iteration also holds Tasks, Test Cases and Test Suites, which the
    Azure DevOps sprint backlog does not list - counting them makes a sprint look
    several times bigger than it does in ADO."""
    t, http = _tracker(_work_item_routes(**{
        _ANY_BACKLOG: _backlog_cfg("Product Backlog Item", "Vulnerability", "Bug"),
    }))
    t.list_work_items(Sprint(id="x", name="Sprint 178", path="Cirrus\\Sprint 178", timeframe=None))
    assert (
        "[System.WorkItemType] IN ('Product Backlog Item', 'Vulnerability', 'Bug')"
    ) in http.query()


def test_backlog_config_uses_the_selected_team() -> None:
    t, http = _tracker(_work_item_routes(), team="Giraffes")
    t.list_work_items(Sprint(id="x", name="Sprint 178", path="Cirrus\\Sprint 178", timeframe=None))
    assert any(
        url.endswith("/Cirrus/Giraffes/_apis/work/backlogconfiguration?api-version=7.1")
        for _m, url, _b in http.calls
    )


def test_backlog_config_failure_lists_every_type() -> None:
    """Over-report rather than fail: an unreadable backlog config must not break
    the picker."""
    t, http = _tracker(_work_item_routes(**{_ANY_BACKLOG: _Resp(403, {}, text="forbidden")}))
    assert t.list_work_items(Sprint(id="x", name="S", path="Cirrus\\S", timeframe=None)) == []
    assert "[System.WorkItemType] IN" not in http.query()  # ORDER BY still mentions it


def test_empty_backlog_config_lists_every_type() -> None:
    t, http = _tracker(_work_item_routes(**{_ANY_BACKLOG: _backlog_cfg()}))
    t.list_work_items(Sprint(id="x", name="S", path="Cirrus\\S", timeframe=None))
    assert "[System.WorkItemType] IN" not in http.query()  # ORDER BY still mentions it
