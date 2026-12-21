"""Form assignment through the API and the scenario engine (Sprint 26, ADR-022)."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.api import assignment, sessions, state
from services.api.auth import SERVICE_KEY_ENV, create_access_token
from services.api.dependencies import get_db
from services.api.session_manager import SessionManager
from services.orchestrator.assignment import FormInfo, TemplateFamily, assign
from services.orchestrator.scenario_engine import ScenarioEngine

_KEY = "k" * 40
PARENT = "scenario_corrupted_warehouse_v2"
FAMILY = TemplateFamily(
    template_id="corrupted_warehouse",
    parent_scenario_id=PARENT,
    forms=[
        FormInfo(
            scenario_id=PARENT,
            domain_pack="retail",
            is_parent=True,
            qa_passed=True,
            baseline_runs=25,
        ),
        FormInfo(scenario_id="cw_var", domain_pack="logistics", qa_passed=True, baseline_runs=25),
    ],
)


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(state, "session_manager", SessionManager())
    monkeypatch.setattr(state, "agent_sessions", {})
    monkeypatch.setattr(state, "fault_injectors", {})
    monkeypatch.setattr(state, "timeout_tasks", {})
    monkeypatch.setattr(state, "producer", None)
    monkeypatch.setattr(sessions, "_persist", AsyncMock())
    monkeypatch.setenv(SERVICE_KEY_ENV, _KEY)
    yield
    for task in list(state.timeout_tasks.values()):
        task.cancel()


@pytest.fixture()
def repo(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    mocks = {
        "candidate_history": AsyncMock(return_value=[]),
        "exposure_counts": AsyncMock(return_value={}),
        "latest_calibration": AsyncMock(return_value=None),
        "save_assignment": AsyncMock(return_value="aid-1"),
        "get_assignment": AsyncMock(return_value=None),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(assignment, name, mock)
    real = assignment.load_family
    monkeypatch.setattr(
        assignment, "load_family", lambda tid: FAMILY if tid == "corrupted_warehouse" else real(tid)
    )
    return mocks


@pytest.fixture()
def client() -> TestClient:
    app = FastAPI()
    app.include_router(sessions.router)
    app.include_router(assignment.router)
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    return TestClient(app)


def _tenant(tenant: str = "tenant-a") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(tenant)}", "X-Tenant-ID": tenant}


def _body(**kw) -> dict[str, object]:  # type: ignore[no-untyped-def]
    return {"candidate_id": "c1", "tenant_id": "tenant-a", **kw}


def test_template_session_gets_an_assigned_form(
    client: TestClient, repo: dict[str, AsyncMock]
) -> None:
    resp = client.post(
        "/sessions", json=_body(template_id="corrupted_warehouse"), headers=_tenant()
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["scenario_id"] in {PARENT}  # uncalibrated variant is field-test only
    assert data["assignment_id"] == "aid-1"
    saved, sid = repo["save_assignment"].await_args.args[1:]
    assert sid == data["session_id"] and saved.scenario_id == data["scenario_id"]
    assert state.session_manager.get(sid).scenario_id == data["scenario_id"]  # type: ignore[union-attr]


def test_field_test_session_can_land_on_the_variant(
    client: TestClient, repo: dict[str, AsyncMock]
) -> None:
    repo["candidate_history"].return_value = [PARENT]
    resp = client.post(
        "/sessions",
        json=_body(template_id="corrupted_warehouse", field_test=True),
        headers=_tenant(),
    )
    assert resp.status_code == 201 and resp.json()["scenario_id"] == "cw_var"


def test_fixed_scenario_sessions_are_unchanged(
    client: TestClient, repo: dict[str, AsyncMock]
) -> None:
    resp = client.post("/sessions", json=_body(scenario_id="anything"), headers=_tenant())
    assert resp.status_code == 201
    assert resp.json()["scenario_id"] == "anything" and resp.json()["assignment_id"] is None
    repo["save_assignment"].assert_not_awaited()


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"scenario_id": "s", "template_id": "corrupted_warehouse"},
        {"scenario_id": "s", "field_test": True},
    ],
)
def test_request_must_name_exactly_one_target(
    client: TestClient, repo: dict[str, AsyncMock], extra: dict[str, object]
) -> None:
    assert client.post("/sessions", json=_body(**extra), headers=_tenant()).status_code == 422


def test_no_eligible_form_is_409_and_creates_no_session(
    client: TestClient, repo: dict[str, AsyncMock]
) -> None:
    repo["candidate_history"].return_value = [PARENT]
    resp = client.post(
        "/sessions", json=_body(template_id="corrupted_warehouse"), headers=_tenant()
    )
    assert resp.status_code == 409
    reasons = {f["scenario_id"]: f["reason"] for f in resp.json()["detail"]["forms"]}
    assert reasons == {PARENT: "already_taken", "cw_var": "not_yet_parallel"}
    assert state.session_manager.all_sessions() == []
    repo["save_assignment"].assert_not_awaited()


def test_unknown_template_is_404(client: TestClient, repo: dict[str, AsyncMock]) -> None:
    resp = client.post("/sessions", json=_body(template_id="nope"), headers=_tenant())
    assert resp.status_code == 404
    assert state.session_manager.all_sessions() == []


def test_another_tenant_cannot_create_by_template(
    client: TestClient, repo: dict[str, AsyncMock]
) -> None:
    resp = client.post(
        "/sessions", json=_body(template_id="corrupted_warehouse"), headers=_tenant("tenant-b")
    )
    assert resp.status_code == 403
    repo["candidate_history"].assert_not_awaited()


def test_history_and_calibration_are_read_for_the_callers_tenant(
    client: TestClient, repo: dict[str, AsyncMock]
) -> None:
    client.post("/sessions", json=_body(template_id="corrupted_warehouse"), headers=_tenant())
    assert repo["candidate_history"].await_args.args[1:] == ("tenant-a", "c1")
    assert repo["latest_calibration"].await_args.args[1] == "tenant-a"


def test_pool_endpoint_lists_reasons_without_exposure(
    client: TestClient, repo: dict[str, AsyncMock]
) -> None:
    repo["exposure_counts"].return_value = {PARENT: 99}
    resp = client.get(
        "/assignment/templates/corrupted_warehouse/pool",
        params={"candidate_id": "c1", "field_test": "true"},
        headers=_tenant(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert {f["scenario_id"]: f["pool"] for f in body["forms"]} == {
        PARENT: "operational",
        "cw_var": "field_test",
    }
    assert "99" not in resp.text and "exposure" not in resp.text
    repo["exposure_counts"].assert_not_awaited()
    assert client.get("/assignment/templates/nope/pool", headers=_tenant()).status_code == 404


def test_templates_endpoint(client: TestClient, repo: dict[str, AsyncMock]) -> None:
    resp = client.get("/assignment/templates", headers=_tenant())
    assert resp.status_code == 200
    by_id = {t["template_id"]: t for t in resp.json()}
    assert by_id["corrupted_warehouse"]["n_forms"] == 2
    assert by_id["silent_pipeline"]["parent_scenario_id"] == "scenario_silent_pipeline_v2"


def test_session_assignment_is_public_part_only(
    client: TestClient, repo: dict[str, AsyncMock]
) -> None:
    rec = assign(
        FAMILY,
        tenant_id="tenant-a",
        candidate_id="c1",
        history=[],
        calibrations={},
        exposure={PARENT: 41},
    )
    repo["get_assignment"].return_value = ("aid-9", rec)
    resp = client.get("/sessions/s1/assignment", headers=_tenant())
    assert resp.status_code == 200
    body = resp.json()
    assert body["assignment_id"] == "aid-9" and body["seed"] == rec.seed
    assert "exposure" not in body
    assert repo["get_assignment"].await_args.args[1:] == ("s1", "tenant-a")
    repo["get_assignment"].return_value = None
    assert client.get("/sessions/s1/assignment", headers=_tenant("tenant-b")).status_code == 404


# --- repository SQL -------------------------------------------------------------------------


def test_repository_queries_are_tenant_scoped() -> None:
    from services.api import assignment as mod  # the real functions, not the fixture mocks

    db = AsyncMock()
    result = AsyncMock()
    result.fetchall = lambda: [("a",), ("b",)]
    db.execute.return_value = result

    async def go() -> list[str]:
        return await mod.candidate_history(db, "t1", "c1")

    assert asyncio.run(go()) == ["a", "b"]
    sql, params = db.execute.await_args.args
    assert "tenant_id = :tid" in str(sql) and params == {"tid": "t1", "cid": "c1"}


def test_purges_cover_form_assignments() -> None:
    from pathlib import Path

    from services.api.admin import _TENANT_TABLES

    assert "form_assignments" in _TENANT_TABLES
    src = Path("services/api/candidates.py").read_text(encoding="utf-8")
    assert "DELETE FROM form_assignments WHERE candidate_id = :cid AND tenant_id = :tid" in src


# --- scenario engine ------------------------------------------------------------------------


def test_engine_provisions_from_template_and_loads_the_assigned_config() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            201,
            json={
                "session_id": "s1",
                "candidate_id": "c1",
                "scenario_id": PARENT,
                "tenant_id": "t",
                "state": "ACTIVE",
                "started_at": "2026-12-21T10:00:00+00:00",
                "assignment_id": "aid-1",
            },
        )

    async def go():  # type: ignore[no-untyped-def]
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await ScenarioEngine(
                api_base_url="http://api", http_client=http, service_key=_KEY
            ).provision_from_template("corrupted_warehouse", "c1", "t", field_test=True)

    result = asyncio.run(go())
    sent = json.loads(seen[0].content)
    assert sent == {
        "candidate_id": "c1",
        "template_id": "corrupted_warehouse",
        "field_test": True,
        "tenant_id": "t",
    }
    assert seen[0].headers["X-Service-Key"] == _KEY
    assert result.scenario_id == PARENT and result.config.scenario_id == PARENT
