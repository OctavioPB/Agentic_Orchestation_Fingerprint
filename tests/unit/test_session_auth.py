"""DELETE /sessions/{id} authentication and tenant scoping (pre-merge review follow-up)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.api import sessions, state
from services.api.auth import SERVICE_KEY_ENV, create_access_token
from services.api.dependencies import get_db
from services.api.session_manager import SessionManager, SessionState
from services.orchestrator.scenario_engine import ScenarioEngine

_KEY = "k" * 40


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


@pytest.fixture()
def client() -> TestClient:
    app = FastAPI()
    app.include_router(sessions.router)
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    return TestClient(app)


def _session(tenant: str = "tenant-a") -> str:
    rec = state.session_manager.create(candidate_id="c1", scenario_id="s", tenant_id=tenant)
    state.session_manager.transition(rec.session_id, SessionState.ACTIVE)
    return rec.session_id


def _tenant(tenant: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(tenant)}", "X-Tenant-ID": tenant}


def _state(sid: str) -> SessionState:
    return state.session_manager.get(sid).state  # type: ignore[union-attr]


def test_no_credentials_is_rejected_and_the_session_stays_active(client: TestClient) -> None:
    sid = _session()
    assert client.delete(f"/sessions/{sid}").status_code == 401
    assert _state(sid) == SessionState.ACTIVE


def test_owner_tenant_can_end_its_session(client: TestClient) -> None:
    sid = _session("tenant-a")
    assert client.delete(f"/sessions/{sid}", headers=_tenant("tenant-a")).status_code == 200
    assert _state(sid) == SessionState.COMPLETED


def test_another_tenant_gets_404_and_cannot_end_it(client: TestClient) -> None:
    sid = _session("tenant-a")
    resp = client.delete(f"/sessions/{sid}", headers=_tenant("tenant-b"))
    assert resp.status_code == 404
    # Indistinguishable from a session that does not exist.
    missing = client.delete("/sessions/nope", headers=_tenant("tenant-b"))
    assert resp.json() == {"detail": f"Session {sid!r} not found"}
    assert missing.status_code == 404
    assert _state(sid) == SessionState.ACTIVE


def test_tenant_header_must_match_the_token(client: TestClient) -> None:
    sid = _session("tenant-a")
    headers = {**_tenant("tenant-b"), "X-Tenant-ID": "tenant-a"}
    assert client.delete(f"/sessions/{sid}", headers=headers).status_code == 403
    assert _state(sid) == SessionState.ACTIVE


def test_orchestrator_key_can_end_any_tenants_session(client: TestClient) -> None:
    sid = _session("tenant-z")
    assert client.delete(f"/sessions/{sid}", headers={"X-Service-Key": _KEY}).status_code == 200
    assert _state(sid) == SessionState.COMPLETED


@pytest.mark.parametrize("configured", ["", "short-key", "z" * 40])
def test_wrong_unset_or_weak_service_key_is_rejected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    monkeypatch.setenv(SERVICE_KEY_ENV, configured)
    sid = _session()
    for sent in (_KEY, "short-key", ""):
        if sent == configured and len(sent) >= 32:
            continue
        resp = client.delete(f"/sessions/{sid}", headers={"X-Service-Key": sent})
        assert resp.status_code == 401, (configured, sent)
    assert _state(sid) == SessionState.ACTIVE


def test_a_bad_service_key_does_not_fall_back_to_tenant_auth(client: TestClient) -> None:
    sid = _session("tenant-a")
    headers = {**_tenant("tenant-a"), "X-Service-Key": "wrong"}
    assert client.delete(f"/sessions/{sid}", headers=headers).status_code == 401


def test_scenario_engine_sends_the_service_key_on_teardown() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"session_id": "s1", "state": "COMPLETED"})

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            await ScenarioEngine(api_base_url="http://api", http_client=http,
                                 service_key=_KEY).teardown("s1")

    asyncio.run(go())
    assert seen[0].method == "DELETE"
    assert seen[0].headers["X-Service-Key"] == _KEY


def test_scenario_engine_reads_the_key_from_the_environment() -> None:
    assert ScenarioEngine(api_base_url="http://api")._auth_headers() == {"X-Service-Key": _KEY}


# --- the other session routes ------------------------------------------------------------


def _body(tenant: str) -> dict[str, str]:
    return {"candidate_id": "c1", "scenario_id": "s", "tenant_id": tenant}


def test_create_requires_credentials(client: TestClient) -> None:
    assert client.post("/sessions", json=_body("tenant-a")).status_code == 401
    assert state.session_manager.all_sessions() == []


def test_tenant_creates_only_for_itself(client: TestClient) -> None:
    ok = client.post("/sessions", json=_body("tenant-a"), headers=_tenant("tenant-a"))
    assert ok.status_code == 201 and ok.json()["tenant_id"] == "tenant-a"
    other = client.post("/sessions", json=_body("tenant-b"), headers=_tenant("tenant-a"))
    assert other.status_code == 403
    assert [r.tenant_id for r in state.session_manager.all_sessions()] == ["tenant-a"]


def test_orchestrator_creates_for_any_tenant(client: TestClient) -> None:
    resp = client.post("/sessions", json=_body("tenant-z"), headers={"X-Service-Key": _KEY})
    assert resp.status_code == 201 and resp.json()["tenant_id"] == "tenant-z"


@pytest.mark.parametrize("suffix", ["", "/events"])
def test_reads_are_scoped_to_the_owner(client: TestClient, suffix: str) -> None:
    sid = _session("tenant-a")
    url = f"/sessions/{sid}{suffix}"
    # Missing tenant headers: 422, as on every get_current_tenant route.
    assert client.get(url).status_code == 422
    assert client.get(url, headers=_tenant("tenant-b")).status_code == 404
    assert client.get(url, headers={"X-Service-Key": _KEY}).status_code == 422
    assert client.get(url, headers=_tenant("tenant-a")).status_code == 200


class _Rows:
    def __init__(self, row: tuple | None) -> None:
        self._row = row

    def fetchone(self) -> tuple | None:
        return self._row


@pytest.fixture()
def fingerprints(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    from services.api import cache, fingerprint_repository

    calls: list[tuple[str, str]] = []

    async def fake_get(_db, session_id: str, tenant_id: str):  # type: ignore[no-untyped-def]
        calls.append((session_id, tenant_id))
        return {"session_id": session_id, "scores": {}}

    monkeypatch.setattr(fingerprint_repository, "get_fingerprint", fake_get)
    monkeypatch.setattr(cache, "fingerprint_cache", cache.InMemoryTTLCache())
    return calls


def test_fingerprint_of_a_live_session_is_owner_only(
    client: TestClient, fingerprints: list[tuple[str, str]]
) -> None:
    sid = _session("tenant-a")
    url = f"/sessions/{sid}/fingerprint"
    assert client.get(url).status_code == 422
    assert client.get(url, headers=_tenant("tenant-b")).status_code == 404
    assert fingerprints == []
    assert client.get(url, headers=_tenant("tenant-a")).status_code == 200
    assert fingerprints == [(sid, "tenant-a")]


def test_fingerprint_of_a_stored_session_is_owner_only(
    fingerprints: list[tuple[str, str]]
) -> None:
    db = AsyncMock()
    db.execute.return_value = _Rows(("tenant-a",))
    app = FastAPI()
    app.include_router(sessions.router)
    app.dependency_overrides[get_db] = lambda: db
    c = TestClient(app)
    # A tenant-b request must not be served from tenant-a's cache entry either.
    assert c.get("/sessions/old/fingerprint", headers=_tenant("tenant-a")).status_code == 200
    assert c.get("/sessions/old/fingerprint", headers=_tenant("tenant-b")).status_code == 404
    assert fingerprints == [("old", "tenant-a")]
