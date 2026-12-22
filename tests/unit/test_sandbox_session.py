"""Binding a session to its sandbox, and the teardown order (review fixes)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from services import airflow_tasks
from services.orchestrator import sandbox_session
from services.orchestrator.sandbox_session import SESSION_FILE, bind_session, unbind_session

ROOT = Path(__file__).resolve().parents[2]


class _Cli:
    def __init__(self, rc: int = 0) -> None:
        self.rc = rc
        self.calls: list[list[str]] = []

    async def __call__(self, args: list[str]) -> tuple[int, str]:
        self.calls.append(args)
        return self.rc, "" if self.rc == 0 else "boom"


def test_bind_writes_the_session_file_as_root() -> None:
    cli = _Cli()
    asyncio.run(bind_session("box1", "sess_abc", docker_cli=cli))
    args = cli.calls[0]
    assert args[:4] == ["exec", "-u", "root", "box1"]
    assert args[-1] == "sess_abc"  # passed as an argument, never interpolated
    assert SESSION_FILE in args[-3]


@pytest.mark.parametrize("bad", ["", "a b", "x;rm -rf /", "$(id)", "a" * 200])
def test_bind_rejects_unsafe_session_ids(bad: str) -> None:
    with pytest.raises(ValueError):
        asyncio.run(bind_session("box1", bad, docker_cli=_Cli()))


def test_bind_failure_is_loud_and_unbind_is_best_effort() -> None:
    with pytest.raises(RuntimeError):
        asyncio.run(bind_session("box1", "sess_abc", docker_cli=_Cli(rc=1)))
    assert asyncio.run(unbind_session("box1", docker_cli=_Cli(rc=1))) is False
    cli = _Cli()
    assert asyncio.run(unbind_session("box1", docker_cli=cli)) is True
    assert cli.calls[0] == ["exec", "-u", "root", "box1", "rm", "-f", SESSION_FILE]


class _Engine:
    order: list[str] = []

    def __init__(self, **_: object) -> None:
        pass

    async def provision(self, scenario_id, candidate_id, tenant_id, **_):  # type: ignore[no-untyped-def]
        _Engine.order.append("provision")
        return SimpleNamespace(
            session_id="sess_1",
            scenario_id=scenario_id,
            state="ACTIVE",
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    async def teardown(self, session_id, archive_dir=None):  # type: ignore[no-untyped-def]
        _Engine.order.append("teardown")
        return SimpleNamespace(
            session_id=session_id,
            state="COMPLETED",
            ended_at=datetime(2026, 1, 1, 1, tzinfo=UTC),
            duration_sec=3600.0,
            archived_log_path=None,
        )


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    import services.orchestrator.scenario_engine as se

    _Engine.order = []
    monkeypatch.setattr(se, "ScenarioEngine", _Engine)

    async def _bind(container_id: str, session_id: str) -> None:
        _Engine.order.append(f"bind:{container_id}:{session_id}")

    async def _unbind(container_id: str) -> bool:
        _Engine.order.append(f"unbind:{container_id}")
        return True

    monkeypatch.setattr(sandbox_session, "bind_session", _bind)
    monkeypatch.setattr(sandbox_session, "unbind_session", _unbind)
    return _Engine


def test_provision_binds_the_session_to_the_sandbox(engine) -> None:  # type: ignore[no-untyped-def]
    out = airflow_tasks.provision_session(
        {"scenario_id": "s", "candidate_id": "c", "container_id": "box1"}
    )
    assert engine.order == ["provision", "bind:box1:sess_1"]
    assert out["command_telemetry"] == "bound"
    engine.order = []
    out = airflow_tasks.provision_session({"scenario_id": "s", "candidate_id": "c"})
    assert engine.order == ["provision"]
    assert out["command_telemetry"].startswith("not_bound")


def test_teardown_unbinds_before_ending(engine) -> None:  # type: ignore[no-untyped-def]
    airflow_tasks.teardown_session({"session_id": "sess_1", "container_id": "box1"})
    assert engine.order == ["unbind:box1", "teardown"]


def test_teardown_dag_ends_the_session_before_the_checks() -> None:
    src = (ROOT / "infra/airflow/dags/orchid_scenario_teardown.py").read_text(encoding="utf-8")
    assert "teardown_session() >> run_outcome_checks()" in src
    assert '@task(trigger_rule="all_done")\n    def run_outcome_checks' in src
