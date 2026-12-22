"""POST /sessions idempotency, rate limits and pagination bounds (Sprint 28, ADR-023).

The key store is faked in memory with the same semantics as the SQL. The SQL itself runs
against PostgreSQL in tests/integration/test_idempotency_pg.py.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from services.api import admin, assignment, idempotency, sessions, state
from services.api.auth import SERVICE_KEY_ENV, create_access_token
from services.api.dependencies import get_db
from services.api.models import CreateSessionRequest
from services.api.session_manager import SessionManager
from services.orchestrator.assignment import FormInfo, TemplateFamily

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
    ],
)
BODY = {"candidate_id": "cand-1", "scenario_id": PARENT, "tenant_id": "tenant-a"}


class FakeStore:
    """In-memory stand-in for the idempotency_keys table."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[str] = []

    async def claim(self, db, *, tenant_id, key, req_hash, candidate_id, now=None):  # type: ignore[no-untyped-def]
        self.calls.append("claim")
        row = self.rows.get((tenant_id, key))
        if row is None:
            self.rows[(tenant_id, key)] = {"hash": req_hash, "response": None}
            return idempotency.Claimed()
        if row["hash"] != req_hash:
            return idempotency.Mismatch()
        if row["response"] is None:
            return idempotency.InProgress()
        return idempotency.Replay(response=row["response"])

    async def complete(self, db, *, tenant_id, key, session_id, response):  # type: ignore[no-untyped-def]
        self.calls.append("complete")
        self.rows[(tenant_id, key)]["response"] = response

    async def release(self, db, *, tenant_id, key):  # type: ignore[no-untyped-def]
        self.calls.append("release")
        row = self.rows.get((tenant_id, key))
        if row is not None and row["response"] is None:
            del self.rows[(tenant_id, key)]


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
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()
    for name in ("claim", "complete", "release"):
        monkeypatch.setattr(idempotency, name, getattr(fake, name))
    return fake


@pytest.fixture()
def repo(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    mocks = {
        "candidate_history": AsyncMock(return_value=[]),
        "exposure_counts": AsyncMock(return_value={}),
        "latest_calibration": AsyncMock(return_value=None),
        "save_assignment": AsyncMock(return_value="aid-1"),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(assignment, name, mock)
    monkeypatch.setattr(assignment, "load_family", lambda tid: FAMILY)
    return mocks


@pytest.fixture()
def client() -> TestClient:
    app = FastAPI()
    app.include_router(sessions.router)
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    return TestClient(app)


def _h(key: str | None = None, tenant: str = "tenant-a") -> dict[str, str]:
    h = {"Authorization": f"Bearer {create_access_token(tenant)}", "X-Tenant-ID": tenant}
    if key is not None:
        h["Idempotency-Key"] = key
    return h


def _n_sessions() -> int:
    return len(state.session_manager._sessions)  # noqa: SLF001


# ── Idempotency ───────────────────────────────────────────────────────────────


def test_without_a_key_the_store_is_not_touched(client: TestClient, store: FakeStore) -> None:
    a = client.post("/sessions", json=BODY, headers=_h())
    b = client.post("/sessions", json=BODY, headers=_h())
    assert a.status_code == b.status_code == 201
    assert a.json()["session_id"] != b.json()["session_id"]
    assert store.calls == []


def test_a_retry_with_the_same_key_returns_the_first_session(
    client: TestClient, store: FakeStore
) -> None:
    first = client.post("/sessions", json=BODY, headers=_h("key-1"))
    retry = client.post("/sessions", json=BODY, headers=_h("key-1"))
    assert first.status_code == retry.status_code == 201
    assert retry.json() == first.json()
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert "Idempotent-Replayed" not in first.headers
    assert _n_sessions() == 1
    assert store.calls == ["claim", "complete", "claim"]


def test_a_template_retry_uses_up_one_form_not_two(
    client: TestClient, store: FakeStore, repo: dict[str, AsyncMock]
) -> None:
    body = {"candidate_id": "cand-1", "template_id": "corrupted_warehouse", "tenant_id": "tenant-a"}
    first = client.post("/sessions", json=body, headers=_h("tpl-1"))
    retry = client.post("/sessions", json=body, headers=_h("tpl-1"))
    assert first.status_code == retry.status_code == 201
    assert retry.json()["assignment_id"] == first.json()["assignment_id"] == "aid-1"
    assert repo["save_assignment"].await_count == 1
    assert _n_sessions() == 1


def test_keys_are_scoped_per_tenant(client: TestClient, store: FakeStore) -> None:
    a = client.post("/sessions", json=BODY, headers=_h("shared"))
    other = {**BODY, "tenant_id": "tenant-b"}
    b = client.post("/sessions", json=other, headers=_h("shared", tenant="tenant-b"))
    assert a.status_code == b.status_code == 201
    assert a.json()["session_id"] != b.json()["session_id"]


def test_the_same_key_with_another_body_is_rejected(client: TestClient, store: FakeStore) -> None:
    assert client.post("/sessions", json=BODY, headers=_h("key-2")).status_code == 201
    changed = {**BODY, "candidate_id": "cand-2"}
    r = client.post("/sessions", json=changed, headers=_h("key-2"))
    assert r.status_code == 422
    assert "different request body" in r.json()["detail"]
    assert _n_sessions() == 1


def test_a_key_still_in_progress_answers_409(client: TestClient, store: FakeStore) -> None:
    req_hash = idempotency.request_hash(CreateSessionRequest(**BODY))
    store.rows[("tenant-a", "busy")] = {"hash": req_hash, "response": None}
    r = client.post("/sessions", json=BODY, headers=_h("busy"))
    assert r.status_code == 409
    assert r.headers["Retry-After"] == "1"
    assert _n_sessions() == 0


@pytest.mark.parametrize("key", ["", "has space", "x" * 256, "tab\tkey", "del\x7f"])
def test_malformed_keys_are_rejected(client: TestClient, store: FakeStore, key: str) -> None:
    r = client.post("/sessions", json=BODY, headers=_h(key))
    assert r.status_code == 422
    assert _n_sessions() == 0
    assert store.calls == []


def test_store_outage_refuses_instead_of_risking_a_duplicate(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(idempotency, "claim", AsyncMock(side_effect=ConnectionError("db down")))
    r = client.post("/sessions", json=BODY, headers=_h("key-3"))
    assert r.status_code == 503
    assert r.headers["Retry-After"] == "5"
    assert _n_sessions() == 0


def test_a_failed_request_frees_its_key_for_a_later_retry(
    client: TestClient, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}
    real = sessions._create_session  # noqa: SLF001

    async def flaky(body, db):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            raise HTTPException(status_code=409, detail="no eligible form")
        return await real(body, db)

    monkeypatch.setattr(sessions, "_create_session", flaky)
    assert client.post("/sessions", json=BODY, headers=_h("key-4")).status_code == 409
    assert ("tenant-a", "key-4") not in store.rows  # the error was not stored
    again = client.post("/sessions", json=BODY, headers=_h("key-4"))
    assert again.status_code == 201
    assert "Idempotent-Replayed" not in again.headers
    assert store.calls == ["claim", "release", "claim", "complete"]


def test_a_failed_completion_still_returns_the_session(
    client: TestClient, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(idempotency, "complete", AsyncMock(side_effect=ConnectionError("lost")))
    r = client.post("/sessions", json=BODY, headers=_h("key-5"))
    assert r.status_code == 201
    assert _n_sessions() == 1


def test_the_request_hash_is_stable_and_covers_every_field() -> None:
    base = CreateSessionRequest(candidate_id="c", template_id="t")
    assert idempotency.request_hash(base) == idempotency.request_hash(
        CreateSessionRequest(template_id="t", candidate_id="c")
    )
    for other in (
        CreateSessionRequest(candidate_id="c", template_id="t", field_test=True),
        CreateSessionRequest(candidate_id="c2", template_id="t"),
        CreateSessionRequest(candidate_id="c", scenario_id="t"),
        CreateSessionRequest(candidate_id="c", template_id="t", tenant_id="x"),
    ):
        assert idempotency.request_hash(other) != idempotency.request_hash(base)


# ── Rate limits and bounds ────────────────────────────────────────────────────


def test_session_creation_is_rate_limited_per_tenant(client: TestClient) -> None:
    for _ in range(100):
        assert client.post("/sessions", json=BODY, headers=_h()).status_code == 201
    r = client.post("/sessions", json=BODY, headers=_h())
    assert r.status_code == 429
    other = {**BODY, "tenant_id": "tenant-b"}
    assert client.post("/sessions", json=other, headers=_h(tenant="tenant-b")).status_code == 201


def test_the_orchestrator_is_not_rate_limited(client: TestClient) -> None:
    for _ in range(105):
        r = client.post("/sessions", json=BODY, headers={"X-Service-Key": _KEY})
        assert r.status_code == 201


@pytest.mark.parametrize(
    "path,code",
    [
        ("/sessions?limit=201", 422),
        ("/sessions?limit=0", 422),
        ("/sessions?offset=-1", 422),
    ],
)
def test_list_pagination_is_bounded(client: TestClient, path: str, code: int) -> None:
    assert client.get(path, headers=_h()).status_code == code


def test_session_reads_are_rate_limited(client: TestClient) -> None:
    sid = client.post("/sessions", json=BODY, headers=_h()).json()["session_id"]
    codes = [client.get(f"/sessions/{sid}", headers=_h()).status_code for _ in range(100)]
    assert codes[:99] == [200] * 99  # the create counted as one request
    assert codes[99] == 429


# ── Purges ────────────────────────────────────────────────────────────────────


def test_purges_cover_idempotency_keys() -> None:
    from pathlib import Path

    assert "idempotency_keys" in admin._TENANT_TABLES  # noqa: SLF001
    src = Path("services/api/candidates.py").read_text(encoding="utf-8")
    # Stored responses name the candidate, so the GDPR purge must remove them.
    assert "DELETE FROM idempotency_keys WHERE candidate_id = :cid AND tenant_id = :tid" in src
