"""Outcome checks, the orchestrator's OutcomeVerifier, and AI-solo baselines (Sprint 14)."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from services.evaluator.baseline import (
    MIN_BASELINE_RUNS,
    add_run,
    load_distribution,
    main,
    run_from_events,
)
from services.evaluator.outcome import (
    OutcomeCheck,
    OutcomeChecks,
    extract_outcome,
    load_outcome_checks,
)
from services.orchestrator.outcome_verifier import OutcomeVerifier
from services.orchestrator.scenario_engine import ScenarioEngine
from services.telemetry.models import EventType
from services.telemetry.topics import TOPIC_MAP

from ._session_builder import SessionBuilder

_REPO = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------------------
# OutcomeCheck
# ---------------------------------------------------------------------------


def _check(**kw: object) -> OutcomeCheck:
    return OutcomeCheck(check_id="c", description="d", command=["true"], **kw)  # type: ignore[arg-type]


def test_exit_code_expectation() -> None:
    assert _check().evaluate(0, "")[0]
    passed, detail = _check().evaluate(1, "")
    assert not passed and "exit code 1" in detail


def test_stdout_int_expectation_uses_last_line() -> None:
    c = _check(expect_stdout_int_min=1)
    assert c.evaluate(0, "warning: something\n3\n") == (True, "value 3")
    assert not c.evaluate(0, "0\n")[0]
    assert not c.evaluate(0, "not a number")[0]
    assert not c.evaluate(0, "")[0]


def test_check_ids_must_be_unique() -> None:
    with pytest.raises(ValidationError):
        OutcomeChecks(version="v", checks=[_check(), _check()])


@pytest.mark.parametrize(
    ("scenario_id", "ids"),
    [
        ("scenario_corrupted_warehouse_v2", ["events_persisted", "consumer_running"]),
        ("scenario_silent_pipeline_v2", ["events_indexed", "dag_loads", "payload_restored"]),
    ],
)
def test_v2_scenarios_declare_outcome_checks(scenario_id: str, ids: list[str]) -> None:
    checks = load_outcome_checks(scenario_id)
    assert checks is not None and checks.check_ids == ids
    assert any(c.chaos_related for c in checks.checks), "each v2 scenario checks recovery"
    # The orchestrator reads the same spec from the scenario config.
    config = ScenarioEngine().load_config(scenario_id)
    assert config.outcome_checks == checks


def test_v1_scenarios_have_no_outcome_checks() -> None:
    assert load_outcome_checks("scenario_corrupted_warehouse_v1") is None
    assert load_outcome_checks("scenario_unknown_v9") is None


def test_payload_restored_check_detects_the_chaos_fault() -> None:
    """The check must fail on exactly the file the CORRUPT_SCHEMA chaos produces."""
    checks = load_outcome_checks("scenario_silent_pipeline_v2")
    assert checks is not None
    check = next(c for c in checks.checks if c.check_id == "payload_restored")
    pattern = check.command[2]
    source = (_REPO / "services/sandbox/workspace_v2/qdrant_ingest.py").read_text()
    # Same substitution ChaosEngine._corrupt_qdrant_schema applies inside the sandbox.
    corrupted = re.sub(r'"session_id": session_id,?\s*', "", source)
    assert pattern in source
    assert pattern not in corrupted


def test_outcome_checked_event_has_a_topic() -> None:
    assert TOPIC_MAP[EventType.OUTCOME_CHECKED] == "orchid.sandbox.outcome_checked"
    schema = json.loads((_REPO / "docs/schema/outcome_checked.avsc").read_text())
    names = {f["name"] for f in schema["fields"]}
    assert {"check_id", "checks_version", "passed", "chaos_related"} <= names


# ---------------------------------------------------------------------------
# extract_outcome
# ---------------------------------------------------------------------------


def test_extract_outcome_latest_result_wins() -> None:
    b = SessionBuilder()
    b.outcome(10, "a", False).outcome(20, "a", True).outcome(15, "b", False)
    outcome = extract_outcome(b.events)
    assert outcome is not None
    assert outcome.results == {"a": True, "b": False}
    assert outcome.checks_version == "test-outcome-1"
    assert outcome.fraction_passed(["a", "b"]) == 0.5
    assert outcome.fraction_passed(["a", "missing"]) is None


def test_extract_outcome_none_without_events() -> None:
    assert extract_outcome(SessionBuilder().end(10).events) is None


# ---------------------------------------------------------------------------
# OutcomeVerifier
# ---------------------------------------------------------------------------


class _Producer:
    def __init__(self) -> None:
        self.events: list = []

    async def emit(self, event: object) -> None:
        self.events.append(event)


def _checks() -> OutcomeChecks:
    return OutcomeChecks(
        version="t-1",
        checks=[
            OutcomeCheck(
                check_id="rows", description="", command=["count"], expect_stdout_int_min=1
            ),
            OutcomeCheck(check_id="alive", description="", command=["pgrep"], chaos_related=True),
            OutcomeCheck(check_id="slow", description="", command=["sleep"], timeout_sec=1),
            OutcomeCheck(check_id="boom", description="", command=["boom"]),
        ],
    )


async def _fake_exec(container_id: str, cmd: list[str]) -> tuple[int, str]:
    assert container_id == "box"
    if cmd == ["count"]:
        return 0, "42\n"
    if cmd == ["pgrep"]:
        return 1, ""
    if cmd == ["sleep"]:
        await asyncio.sleep(5)
        return 0, ""
    raise RuntimeError("docker unavailable")


def test_verifier_runs_every_check_and_emits_one_event_each() -> None:
    producer = _Producer()
    verifier = OutcomeVerifier(telemetry_producer=producer, docker_exec=_fake_exec)
    results = asyncio.run(verifier.run("sess-1", _checks(), "box"))

    by_id = {r.check_id: r for r in results}
    assert by_id["rows"].passed and by_id["rows"].detail == "value 42"
    assert not by_id["alive"].passed and by_id["alive"].chaos_related
    assert not by_id["slow"].passed and "timed out" in by_id["slow"].detail
    assert not by_id["boom"].passed and "docker unavailable" in by_id["boom"].detail

    assert [e.event_type for e in producer.events] == [EventType.OUTCOME_CHECKED] * 4
    payloads = [e.payload for e in producer.events]
    assert {p["check_id"] for p in payloads} == {"rows", "alive", "slow", "boom"}
    assert all(p["checks_version"] == "t-1" for p in payloads)
    # Round trip: what the verifier emits is what the scorer reads.
    events = [e.model_dump(mode="json") for e in producer.events]
    outcome = extract_outcome(events)
    assert outcome is not None
    assert outcome.results == {"rows": True, "alive": False, "slow": False, "boom": False}


def test_verifier_without_producer_still_returns_results() -> None:
    results = asyncio.run(OutcomeVerifier(docker_exec=_fake_exec).run("s", _checks(), "box"))
    assert len(results) == 4


# ---------------------------------------------------------------------------
# AI-solo baseline distribution
# ---------------------------------------------------------------------------


def _scenario_root(tmp_path: Path) -> Path:
    root = tmp_path / "scenarios"
    (root / "v9" / "configs").mkdir(parents=True)
    config = {
        "outcome_checks": {
            "version": "test-outcome-1",
            "checks": [
                {"check_id": "a", "description": "", "command": ["true"]},
                {"check_id": "b", "description": "", "command": ["true"]},
            ],
        }
    }
    (root / "v9" / "configs" / "scenario_x_v9.json").write_text(json.dumps(config))
    return root


def _ai_run(duration: float, a: bool = True, b: bool = True, version: str = "test-outcome-1"):  # noqa: ANN202
    s = SessionBuilder()
    s.outcome(duration - 1, "a", a, version=version).outcome(duration - 1, "b", b, version=version)
    return s.end(duration).events


def test_run_from_events() -> None:
    run = run_from_events(_ai_run(1200, b=False), run_id="r1", model_id="gpt-4o")
    assert run.duration_sec == 1200
    assert run.checks == {"a": True, "b": False}


@pytest.mark.parametrize(
    "events",
    [
        SessionBuilder().events,  # no end
        SessionBuilder().end(100).events,  # no outcome checks
    ],
)
def test_run_from_events_rejects_unusable_sessions(events: list[dict]) -> None:
    with pytest.raises(ValueError):
        run_from_events(events, run_id="r", model_id="m")


def test_add_run_creates_and_appends(tmp_path: Path) -> None:
    root = _scenario_root(tmp_path)
    baselines = tmp_path / "baselines"
    for i in range(3):
        dist = add_run(
            "scenario_x_v9",
            _ai_run(1000 + i),
            run_id=f"r{i}",
            model_id="m",
            baselines_dir=baselines,
            scenarios_root=root,
        )
    assert len(dist.runs) == 3
    loaded = load_distribution("scenario_x_v9", baselines)
    assert loaded is not None and loaded.checks_version == "test-outcome-1"
    assert [r.run_id for r in loaded.runs] == ["r0", "r1", "r2"]


def test_add_run_refuses_duplicates_and_version_mismatch(tmp_path: Path) -> None:
    root = _scenario_root(tmp_path)
    baselines = tmp_path / "baselines"
    kw = {"model_id": "m", "baselines_dir": baselines, "scenarios_root": root}
    add_run("scenario_x_v9", _ai_run(1000), run_id="r0", **kw)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="already recorded"):
        add_run("scenario_x_v9", _ai_run(1000), run_id="r0", **kw)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="checks"):
        add_run("scenario_x_v9", _ai_run(1000, version="old-1"), run_id="r1", **kw)  # type: ignore[arg-type]
    partial = SessionBuilder().outcome(10, "a", True).end(20).events
    with pytest.raises(ValueError, match="missing outcome checks: b"):
        add_run("scenario_x_v9", partial, run_id="r2", **kw)  # type: ignore[arg-type]


def test_add_run_refuses_scenarios_without_checks(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no outcome checks"):
        add_run(
            "scenario_corrupted_warehouse_v1",
            _ai_run(100),
            run_id="r",
            model_id="m",
            baselines_dir=tmp_path,
        )


def test_no_v2_baseline_distribution_is_shipped_yet() -> None:
    """Guard against fabricated baselines: v2 runs must come from real AI-solo sessions."""
    for sid in ("scenario_corrupted_warehouse_v2", "scenario_silent_pipeline_v2"):
        dist = load_distribution(sid)
        assert dist is None or len(dist.runs) >= MIN_BASELINE_RUNS


def test_cli_show_reports_missing_distribution(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["show", "--scenario", "scenario_unknown_v9"]) == 1
    assert "no AI-solo distribution" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Sandbox command emitter (CODE_EXECUTED from the bash hook)
# ---------------------------------------------------------------------------


def _emitter():  # noqa: ANN202
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "emit_command", _REPO / "services/sandbox/emit_command.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_emitted_event_carries_command_and_status_only() -> None:
    em = _emitter()
    event = em.build_event("sess-1", "x" * 5000, 2)
    assert event["event_type"] == "CODE_EXECUTED"
    assert event["payload"]["exit_code"] == 2
    assert len(event["payload"]["command"]) == em.MAX_COMMAND_CHARS
    assert event["payload"]["stdout"] == "" and event["payload"]["stderr"] == ""
    # The scorer can read what the sandbox emits.
    from services.evaluator.process import action_sequence

    ok = em.build_event("sess-1", "pytest -q", 0)
    assert [a.symbol for a in action_sequence([ok])] == ["test"]


def test_emitter_is_a_noop_without_session(monkeypatch: pytest.MonkeyPatch) -> None:
    em = _emitter()
    monkeypatch.delenv("ORCHID_SESSION_ID", raising=False)
    assert em.main(["0", "ls"]) == 0
    monkeypatch.setenv("ORCHID_SESSION_ID", "s")
    assert em.main(["not-a-number", "ls"]) == 0


def test_emitter_reads_the_bound_session_file(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    em = _emitter()
    f = tmp_path / "session_id"
    monkeypatch.delenv("ORCHID_SESSION_ID", raising=False)
    monkeypatch.setattr(em, "SESSION_FILE", str(f))
    assert em.current_session_id() == ""
    f.write_text("sess_abc\n", encoding="utf-8")
    assert em.current_session_id() == "sess_abc"
    monkeypatch.setenv("ORCHID_SESSION_ID", "sess_env")
    assert em.current_session_id() == "sess_env"
