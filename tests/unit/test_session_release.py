"""Finished sessions release their in-memory runtime (review fix, ADR-005 state)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.api import sessions, state
from services.api.dependencies import get_db
from services.api.session_manager import SessionManager, SessionState


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(state, "session_manager", SessionManager())
    monkeypatch.setattr(state, "agent_sessions", {})
    monkeypatch.setattr(state, "fault_injectors", {})
    monkeypatch.setattr(state, "timeout_tasks", {})
    monkeypatch.setattr(state, "producer", None)
    monkeypatch.setattr(sessions, "_persist", AsyncMock())
    yield


def _active_session() -> str:
    rec = state.session_manager.create(candidate_id="c1", scenario_id="s", tenant_id="t")
    state.session_manager.transition(rec.session_id, SessionState.ACTIVE)
    state.agent_sessions[rec.session_id] = {"DELTA": object()}  # type: ignore[dict-item]
    state.fault_injectors[rec.session_id] = object()  # type: ignore[assignment]
    return rec.session_id


def test_release_drops_every_runtime_entry_and_cancels_the_watchdog() -> None:
    task = MagicMock()
    task.done.return_value = False
    state.agent_sessions["x"] = {}
    state.fault_injectors["x"] = object()  # type: ignore[assignment]
    state.timeout_tasks["x"] = task
    state.release_session("x")
    assert "x" not in state.agent_sessions
    assert "x" not in state.fault_injectors
    assert "x" not in state.timeout_tasks
    task.cancel.assert_called_once()
    state.release_session("x")  # idempotent


def test_ending_a_session_releases_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCHID_SERVICE_KEY", "k" * 40)
    sid = _active_session()
    app = FastAPI()
    app.include_router(sessions.router)
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    resp = TestClient(app).delete(f"/sessions/{sid}", headers={"X-Service-Key": "k" * 40})
    assert resp.status_code == 200
    assert sid not in state.agent_sessions
    assert sid not in state.fault_injectors


def test_timeout_releases_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    sid = _active_session()
    monkeypatch.setattr(sessions, "_SANDBOX_MAX_DURATION_SEC", 0)
    asyncio.run(sessions._run_timeout(sid))
    assert state.session_manager.get(sid).state == SessionState.COMPLETED  # type: ignore[union-attr]
    assert sid not in state.agent_sessions
    assert sid not in state.fault_injectors
