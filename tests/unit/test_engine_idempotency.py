"""The orchestrator's POST /sessions: Idempotency-Key and retries (Sprint 29, ADR-023)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import httpx
import pytest

from services import airflow_tasks
from services.orchestrator.scenario_engine import ScenarioEngine

PARENT = "scenario_corrupted_warehouse_v2"
OK = {
    "session_id": "s1",
    "candidate_id": "c1",
    "scenario_id": PARENT,
    "tenant_id": "t",
    "state": "active",
    "started_at": "2026-12-22T10:00:00+00:00",
}

Step = Callable[[httpx.Request], httpx.Response]


def _run(
    steps: list[Step], **provision_kw: object
) -> tuple[object, list[httpx.Request], list[float]]:
    seen: list[httpx.Request] = []
    slept: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return steps[min(len(seen), len(steps)) - 1](request)

    async def sleep(sec: float) -> None:
        slept.append(sec)

    async def go():  # type: ignore[no-untyped-def]
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            engine = ScenarioEngine(
                api_base_url="http://api", http_client=http, service_key="k" * 40, sleep=sleep
            )
            return await engine.provision(PARENT, "c1", "t", **provision_kw)

    return asyncio.run(go()), seen, slept


def ok(_: httpx.Request) -> httpx.Response:
    return httpx.Response(201, json=OK)


def status(code: int, **headers: str) -> Step:
    return lambda _: httpx.Response(code, json={"detail": "x"}, headers=headers)


def drop(_: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("response lost")


def _keys(seen: list[httpx.Request]) -> set[str]:
    return {r.headers["Idempotency-Key"] for r in seen}


def test_every_request_carries_a_key() -> None:
    result, seen, slept = _run([ok])
    assert len(seen) == 1 and slept == []
    assert _keys(seen) == {next(iter(_keys(seen)))}
    assert next(iter(_keys(seen))).startswith("orchestrator-")
    assert result.session_id == "s1"  # type: ignore[attr-defined]


def test_a_given_key_is_sent_as_is() -> None:
    _, seen, _ = _run([ok], idempotency_key="airflow:run-7")
    assert _keys(seen) == {"airflow:run-7"}


def test_a_lost_response_is_retried_with_the_same_key() -> None:
    result, seen, slept = _run([drop, ok])
    assert len(seen) == 2 and len(_keys(seen)) == 1
    assert slept == [0.5]
    assert result.session_id == "s1"  # type: ignore[attr-defined]


def test_5xx_is_retried_with_backoff_and_retry_after() -> None:
    _, seen, slept = _run([status(502), status(503, **{"Retry-After": "5"}), status(504), ok])
    assert len(seen) == 4 and len(_keys(seen)) == 1
    assert slept == [0.5, 5.0, 2.0]


def test_in_progress_409_is_retried() -> None:
    _, seen, slept = _run([status(409, **{"Retry-After": "1"}), ok])
    assert len(seen) == 2 and slept == [1.0]


@pytest.mark.parametrize("code", [400, 401, 403, 404, 409, 422])
def test_client_errors_are_not_retried(code: int) -> None:
    # A 409 without Retry-After is "no eligible form": retrying cannot help.
    with pytest.raises(httpx.HTTPStatusError):
        _run([status(code), ok])


def test_retries_are_bounded() -> None:
    for step, error in ((status(503), httpx.HTTPStatusError), (drop, httpx.ReadTimeout)):
        seen: list[httpx.Request] = []

        def record(request: httpx.Request, step: Step = step) -> httpx.Response:
            seen.append(request)
            return step(request)

        with pytest.raises(error):
            _run([record])
        assert len(seen) == 4  # four attempts, then the error reaches the caller


def test_retry_after_is_capped_and_dates_fall_back() -> None:
    _, _, slept = _run(
        [status(503, **{"Retry-After": "3600"}), status(503, **{"Retry-After": "Wed, 21 Oct"}), ok]
    )
    assert slept == [10.0, 1.0]


def test_the_body_is_unchanged() -> None:
    _, seen, _ = _run([ok])
    assert json.loads(seen[0].content) == {
        "candidate_id": "c1",
        "scenario_id": PARENT,
        "tenant_id": "t",
    }
    assert seen[0].headers["X-Service-Key"] == "k" * 40


# ── Airflow task ──────────────────────────────────────────────────────────────


def test_the_airflow_key_comes_from_the_run() -> None:
    assert airflow_tasks.provision_key({"run_id": "manual__1"}) == (
        "airflow:orchid_scenario_provision:manual__1"
    )
    assert airflow_tasks.provision_key({"run_id": "r", "idempotency_key": "mine"}) == "mine"
    assert airflow_tasks.provision_key({}) is None


def test_the_airflow_task_routes_templates_and_passes_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import services.orchestrator.scenario_engine as se

    calls: list[tuple[str, tuple, dict]] = []
    res = SimpleNamespace(
        session_id="s",
        scenario_id=PARENT,
        state="active",
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    class _Engine:
        def __init__(self, **_: object) -> None:
            pass

        async def provision(self, *a, **kw):  # type: ignore[no-untyped-def]
            calls.append(("provision", a, kw))
            return res

        async def provision_from_template(self, *a, **kw):  # type: ignore[no-untyped-def]
            calls.append(("template", a, kw))
            return res

    monkeypatch.setattr(se, "ScenarioEngine", _Engine)
    airflow_tasks.provision_session({"scenario_id": PARENT, "candidate_id": "c", "run_id": "r1"})
    airflow_tasks.provision_session(
        {
            "scenario_id": PARENT,  # the DAG default; template_id wins
            "template_id": "corrupted_warehouse",
            "field_test": True,
            "candidate_id": "c",
            "run_id": "r2",
        }
    )
    assert calls[0] == (
        "provision",
        (PARENT, "c", "default"),
        {"idempotency_key": "airflow:orchid_scenario_provision:r1"},
    )
    assert calls[1] == (
        "template",
        ("corrupted_warehouse", "c", "default"),
        {"field_test": True, "idempotency_key": "airflow:orchid_scenario_provision:r2"},
    )


def test_the_dag_passes_the_run_id() -> None:
    from pathlib import Path

    src = Path("infra/airflow/dags/orchid_scenario_provision.py").read_text(encoding="utf-8")
    assert '"run_id": context["run_id"]' in src


# ── Engine against the real API router ────────────────────────────────────────


def test_a_lost_response_against_the_api_yields_one_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server creates the session, the response is lost, the engine retries: the API
    replays the first session and no second one exists."""
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from tests.unit.test_idempotency_api import FakeStore

    from services.api import idempotency, sessions, state
    from services.api.auth import SERVICE_KEY_ENV
    from services.api.dependencies import get_db
    from services.api.session_manager import SessionManager

    key = "k" * 40
    monkeypatch.setenv(SERVICE_KEY_ENV, key)
    monkeypatch.setattr(state, "session_manager", SessionManager())
    monkeypatch.setattr(state, "timeout_tasks", {})
    monkeypatch.setattr(state, "producer", None)
    monkeypatch.setattr(sessions, "_persist", AsyncMock())
    store = FakeStore()
    for name in ("claim", "complete", "release"):
        monkeypatch.setattr(idempotency, name, getattr(store, name))
    app = FastAPI()
    app.include_router(sessions.router)
    app.dependency_overrides[get_db] = lambda: AsyncMock()

    class LoseFirstResponse(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.inner = httpx.ASGITransport(app=app)
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            response = await self.inner.handle_async_request(request)
            self.calls += 1
            if self.calls == 1:
                await response.aread()
                raise httpx.ReadTimeout("response lost after the server committed")
            return response

    transport = LoseFirstResponse()
    slept: list[float] = []

    async def sleep(sec: float) -> None:
        slept.append(sec)

    async def go():  # type: ignore[no-untyped-def]
        async with httpx.AsyncClient(transport=transport) as http:
            engine = ScenarioEngine(
                api_base_url="http://api", http_client=http, service_key=key, sleep=sleep
            )
            return await engine.provision(PARENT, "c1", "t")

    try:
        result = asyncio.run(go())
        assert transport.calls == 2 and slept == [0.5]
        assert len(state.session_manager._sessions) == 1  # noqa: SLF001
        assert result.session_id in state.session_manager._sessions  # noqa: SLF001
        assert store.calls == ["claim", "complete", "claim"]
    finally:
        for task in list(state.timeout_tasks.values()):
            task.cancel()
