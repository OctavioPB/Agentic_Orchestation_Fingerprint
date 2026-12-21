"""AI-solo baseline harness (services/orchestrator/ai_solo.py) — no Docker, no LLM API."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.evaluator.baseline import MIN_BASELINE_RUNS, add_run, load_distribution
from services.evaluator.process import action_sequence
from services.evaluator.scoring import efficiency_ratio
from services.orchestrator.ai_solo import (
    AiSoloConfig,
    AiSoloRunner,
    SandboxLauncher,
    TrafficFeeder,
    parse_action,
    record_result,
    truncate_middle,
)
from services.orchestrator.scenario_engine import ScenarioConfig, ScenarioEngine

_SID = "scenario_corrupted_warehouse_v2"


def _scenario(trigger_at_sec: int = 0) -> ScenarioConfig:
    cfg = ScenarioEngine().load_config(_SID)
    chaos = cfg.chaos_config.model_copy(update={"trigger_at_sec": trigger_at_sec})
    return cfg.model_copy(update={"chaos_config": chaos})


def _run(cmd: str) -> str:
    return json.dumps({"thought": "t", "action": "run", "command": cmd})


def _finish(summary: str = "done") -> str:
    return json.dumps({"thought": "t", "action": "finish", "summary": summary})


class _ScriptedLLM(LLMClient):
    def __init__(self, replies: list[str], fail_at: int | None = None) -> None:
        self._replies = list(replies)
        self.calls: list[list[dict[str, str]]] = []
        self.kwargs: list[dict] = []
        self._fail_at = fail_at

    async def acomplete(self, messages, model, max_tokens=1024, temperature=0.7):  # noqa: ANN001, ANN201
        self.calls.append([dict(m) for m in messages])
        self.kwargs.append({"model": model, "temperature": temperature})
        if self._fail_at is not None and len(self.calls) == self._fail_at:
            raise RuntimeError("API down")
        content = self._replies.pop(0) if self._replies else _finish()
        return LLMResponse(
            content=content,
            model="gpt-4o-2024-08-06",
            latency_ms=5,
            prompt_tokens=100,
            completion_tokens=20,
        )


class _Sandbox:
    """Fake docker exec: a tiny model of the corrupted-warehouse sandbox."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.consumer_alive = False

    async def __call__(self, container_id: str, cmd: list[str]) -> tuple[int, str]:
        self.calls.append(cmd)
        if cmd[:1] == ["cat"]:
            return 0, "# The Corrupted Warehouse\nFix pipeline.py."
        if cmd[:1] == ["pkill"]:  # KILL_CONSUMER chaos
            self.consumer_alive = False
            return 0, ""
        if cmd[:1] == ["sqlite3"]:  # outcome check events_persisted
            return 0, "7\n"
        if cmd[:2] == ["pgrep", "-f"]:  # outcome check consumer_running
            return (0, "123") if self.consumer_alive else (1, "")
        if cmd[:1] == ["timeout"]:
            script = cmd[-1].split("&& ", 1)[1]
            if "nohup python3 pipeline.py" in script:
                self.consumer_alive = True
                return 0, ""
            if script.startswith("sleep"):
                return 124, ""
            if script.startswith("yes"):
                return 0, "y\n" * 5000
            if script.startswith(("false", "python3 check.py")):
                return 1, "boom"
            return 0, f"ran: {script}"
        return 1, f"unexpected {cmd}"


def _go(llm: LLMClient, sandbox: _Sandbox, scenario: ScenarioConfig, **cfg):  # noqa: ANN003, ANN202
    config = AiSoloConfig.for_scenario(scenario, check_in_grace_sec=0, **cfg)
    runner = AiSoloRunner(llm, docker_exec=sandbox, system_prompt="SYSTEM")
    return asyncio.run(runner.run(scenario, "box", config, run_id="run-1"))


# ---------------------------------------------------------------------------
# Protocol helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (_run("ls"), ("run", "ls")),
        ("Sure!\n```json\n" + _run("cat x") + "\n```", ("run", "cat x")),
        ('{"oops": }  then ' + _finish("ok"), ("finish", "")),
        (_finish("all fixed"), ("finish", "")),
    ],
)
def test_parse_action(text: str, expected: tuple[str, str]) -> None:
    action = parse_action(text)
    assert action is not None
    assert (action.action, action.command) == expected


@pytest.mark.parametrize(
    "text",
    ["no json here", '{"action": "dance"}', '{"action": "run", "command": "  "}', "[1, 2]"],
)
def test_parse_action_rejects(text: str) -> None:
    assert parse_action(text) is None


def test_truncate_middle_keeps_both_ends() -> None:
    text = "A" * 1000 + "B" * 1000
    out = truncate_middle(text, 300)
    assert len(out) < 400 and out.startswith("A") and out.endswith("B")
    assert "truncated" in out
    assert truncate_middle("short", 300) == "short"


def test_config_defaults_to_the_sub_agents() -> None:
    scenario = _scenario()
    config = AiSoloConfig.for_scenario(scenario)
    assert config.model == "gpt-4o"
    assert config.temperature == scenario.sub_agent_temperature
    assert config.max_duration_sec == scenario.max_duration_sec


# ---------------------------------------------------------------------------
# Full runs
# ---------------------------------------------------------------------------


def test_full_run_produces_a_comparable_session() -> None:
    sandbox = _Sandbox()
    llm = _ScriptedLLM(
        [
            _run("cat pipeline.py"),
            _run("python3 check.py"),
            _run("sed -i 's/latest/earliest/' pipeline.py"),
            _run("nohup python3 pipeline.py > pipeline.log 2>&1 &"),
            _finish("pipeline fixed"),
        ]
    )
    result = _go(llm, sandbox, _scenario(trigger_at_sec=0))

    assert result.end_reason == "finished" and result.recordable
    assert result.steps == 4 and result.llm_calls == 5
    assert result.total_tokens == 5 * 120
    assert result.model_id == "gpt-4o-2024-08-06"
    types = [e["event_type"] for e in result.events]
    assert types[0] == "SCENARIO_STARTED"
    assert "CHAOS_INJECTED" in types
    assert types.count("CODE_EXECUTED") == 4
    assert types.count("OUTCOME_CHECKED") == 2
    ended = types.index("SCENARIO_ENDED")
    assert all(t == "OUTCOME_CHECKED" for t in types[ended + 1 :])
    assert result.checks["events_persisted"] is True

    # Commands carry exit codes only, like the candidate shell hook, and decode as actions.
    code = [e for e in result.events if e["event_type"] == "CODE_EXECUTED"]
    assert [e["payload"]["exit_code"] for e in code] == [0, 1, 0, 0]
    assert all(e["payload"]["stdout"] == "" for e in code)
    assert [a.symbol for a in action_sequence(result.events)] == [
        "inspect",
        "run_fail",
        "mutate",
        "run_ok",
    ]
    # The model saw the brief and each command's result.
    first = llm.calls[0]
    assert first[0]["content"] == "SYSTEM"
    assert "Corrupted Warehouse" in first[1]["content"]
    assert llm.calls[2][-1]["content"].startswith("exit_code=1")
    assert all(k["model"] == "gpt-4o" and k["temperature"] == 0.2 for k in llm.kwargs)


def test_commands_run_in_the_project_dir_with_a_time_limit() -> None:
    sandbox = _Sandbox()
    _go(_ScriptedLLM([_run("ls"), _finish()]), sandbox, _scenario(), command_timeout_sec=45)
    argv = next(c for c in sandbox.calls if c[:1] == ["timeout"])
    assert argv[:4] == ["timeout", "45", "bash", "-c"]
    assert argv[4] == "cd /home/coder/project && ls"


def test_killed_command_and_long_output_are_reported() -> None:
    llm = _ScriptedLLM([_run("sleep 999"), _run("yes"), _finish()])
    _go(llm, _Sandbox(), _scenario(), output_chars=500)
    assert "(killed: time limit)" in llm.calls[1][-1]["content"]
    observation = llm.calls[2][-1]["content"]
    assert "truncated" in observation and len(observation) < 700


def test_finishing_before_the_fault_triggers_one_check_in_after_it() -> None:
    sandbox = _Sandbox()
    llm = _ScriptedLLM(
        [
            _run("nohup python3 pipeline.py > pipeline.log 2>&1 &"),
            _finish("first pass"),
            _run("pgrep -f pipeline.py"),
            _run("nohup python3 pipeline.py > pipeline.log 2>&1 &"),
            _finish("restarted after crash"),
        ]
    )
    result = _go(llm, sandbox, _scenario(trigger_at_sec=1))
    assert result.checked_in
    assert result.end_reason == "finished" and result.summary == "restarted after crash"
    check_in = llm.calls[2][-1]["content"]
    assert "still on call" in check_in
    assert "chaos" not in check_in.lower() and "kill" not in check_in.lower()
    types = [e["event_type"] for e in result.events]
    # The fault landed before the check-in commands ran.
    chaos_at = types.index("CHAOS_INJECTED")
    code_idx = [i for i, t in enumerate(types) if t == "CODE_EXECUTED"]
    assert code_idx[0] < chaos_at < code_idx[1]
    assert result.checks["consumer_running"] is True


def test_timeout_ends_the_run_and_cancels_pending_chaos() -> None:
    # Anchored on real time: ChaosEngine waits on the wall clock, so the fault stays pending.
    t0 = datetime.now(UTC)
    ticks = iter(range(0, 10**6, 700))

    def clock() -> datetime:
        return t0 + timedelta(seconds=next(ticks))

    sandbox = _Sandbox()
    config = AiSoloConfig.for_scenario(_scenario(trigger_at_sec=3000), max_duration_sec=2000)
    runner = AiSoloRunner(
        _ScriptedLLM([_run("ls")] * 50), docker_exec=sandbox, clock=clock, system_prompt="S"
    )
    result = asyncio.run(runner.run(_scenario(trigger_at_sec=3000), "box", config))
    assert result.end_reason == "timeout"
    ended = next(e for e in result.events if e["event_type"] == "SCENARIO_ENDED")
    assert ended["payload"]["reason"] == "timeout"
    assert "CHAOS_INJECTED" not in [e["event_type"] for e in result.events]


def test_step_limit() -> None:
    result = _go(_ScriptedLLM([_run("ls")] * 10), _Sandbox(), _scenario(), max_steps=3)
    assert result.end_reason == "max_steps" and result.steps == 3


def test_protocol_failures_end_the_run_but_are_recorded_as_ai_failure() -> None:
    llm = _ScriptedLLM(["I think we should look at the file.", "Let me check", "hmm"])
    result = _go(llm, _Sandbox(), _scenario())
    assert result.end_reason == "protocol_failure"
    assert "exactly one JSON object" in llm.calls[1][-1]["content"]
    assert result.recordable


def test_llm_error_is_never_recorded(tmp_path: Path) -> None:
    result = _go(_ScriptedLLM([_run("ls")], fail_at=2), _Sandbox(), _scenario())
    assert result.end_reason == "llm_error" and not result.recordable
    with pytest.raises(ValueError, match="not recorded"):
        record_result(result, baselines_dir=tmp_path, archive_dir=None)


# ---------------------------------------------------------------------------
# Recording → scoring, end to end
# ---------------------------------------------------------------------------


def _shift(events: list[dict], sec: float) -> list[dict]:
    """Stretch the run: move SCENARIO_ENDED (and later events) *sec* seconds later."""
    out, later = [], False
    for e in events:
        e = json.loads(json.dumps(e))
        later = later or e["event_type"] == "SCENARIO_ENDED"
        if later:
            ts = datetime.fromisoformat(e["timestamp"]) + timedelta(seconds=sec)
            e["timestamp"] = ts.isoformat()
        out.append(e)
    return out


def test_recorded_runs_make_efficiency_scoreable(tmp_path: Path) -> None:
    baselines, archive = tmp_path / "baselines", tmp_path / "runs"
    llm_replies = [_run("nohup python3 pipeline.py > pipeline.log 2>&1 &"), _finish()]
    for i in range(MIN_BASELINE_RUNS):
        result = _go(_ScriptedLLM(list(llm_replies)), _Sandbox(), _scenario())
        result = result.model_copy(
            update={"run_id": f"run-{i}", "events": _shift(result.events, 1800 + 30 * i)}
        )
        dist = record_result(result, baselines_dir=baselines, archive_dir=archive)
    assert len(dist.runs) == MIN_BASELINE_RUNS
    run = dist.runs[0]
    assert run.prompt_version == "ai-solo-v1" and run.end_reason == "finished"
    assert run.llm_calls == 2 and run.total_tokens == 240
    archived = json.loads((archive / _SID / "run-0.json").read_text())
    assert archived["run_type"] == "ai_solo" and archived["events"]

    # A candidate who resolved both checks faster than every AI-solo run beats them all.
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    candidate = [
        {"event_type": "SCENARIO_STARTED", "timestamp": t0.isoformat(), "payload": {}},
        *[
            {
                "event_type": "OUTCOME_CHECKED",
                "timestamp": (t0 + timedelta(seconds=600)).isoformat(),
                "payload": {"check_id": c, "checks_version": "cw2-outcome-1", "passed": True},
            }
            for c in ("events_persisted", "consumer_running")
        ],
        {
            "event_type": "SCENARIO_ENDED",
            "timestamp": (t0 + timedelta(seconds=600)).isoformat(),
            "payload": {},
        },
    ]
    r = efficiency_ratio(candidate, _SID, baselines, seed="c")
    assert r.status == "scored" and r.method == "superiority_over_ai_solo"
    assert r.details["baseline_runs"] == MIN_BASELINE_RUNS
    assert r.value == 1.0


def test_concurrent_recording_loses_no_run(tmp_path: Path) -> None:
    base = _go(_ScriptedLLM([_finish()]), _Sandbox(), _scenario())
    events = _shift(base.events, 1200)
    errors: list[Exception] = []

    def record(i: int) -> None:
        try:
            add_run(_SID, events, run_id=f"r{i}", model_id="m", baselines_dir=tmp_path)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=record, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    dist = load_distribution(_SID, tmp_path)
    assert dist is not None and len(dist.runs) == 12
    assert not list(tmp_path.glob("*.lock"))


# ---------------------------------------------------------------------------
# Sandbox launcher
# ---------------------------------------------------------------------------


def test_launcher_starts_a_fresh_container_and_waits_until_ready() -> None:
    cli_calls: list[list[str]] = []
    probes = iter([1, 1, 0])

    async def cli(args: list[str]) -> tuple[int, str]:
        cli_calls.append(args)
        return 0, "abc123\n"

    async def exec_(cid: str, cmd: list[str]) -> tuple[int, str]:
        assert cid == "abc123" and cmd[0] == "test"
        return next(probes), ""

    launcher = SandboxLauncher(docker_cli=cli, docker_exec=exec_, poll_sec=0)
    cid = asyncio.run(launcher.start(_scenario(), "run-9", network="orchid_default"))
    assert cid == "abc123"
    run = cli_calls[0]
    assert run[:2] == ["run", "-d"]
    assert f"SCENARIO_ID={_SID}" in run
    assert run[run.index("--network") + 1] == "orchid_default"
    assert run[-1] == "orchid-sandbox:latest"
    asyncio.run(launcher.stop(cid))
    assert cli_calls[-1] == ["rm", "-f", "abc123"]


def test_launcher_removes_a_container_that_never_gets_ready() -> None:
    cli_calls: list[list[str]] = []

    async def cli(args: list[str]) -> tuple[int, str]:
        cli_calls.append(args)
        return 0, "abc\n"

    async def exec_(cid: str, cmd: list[str]) -> tuple[int, str]:
        return 1, ""

    launcher = SandboxLauncher(
        docker_cli=cli, docker_exec=exec_, poll_sec=0.01, ready_timeout_sec=0.03
    )
    with pytest.raises(TimeoutError):
        asyncio.run(launcher.start(_scenario(), "run-x"))
    assert cli_calls[-1] == ["rm", "-f", "abc"]


def test_launcher_reports_docker_run_failure() -> None:
    async def cli(args: list[str]) -> tuple[int, str]:
        return 125, "Unable to find image"

    launcher = SandboxLauncher(docker_cli=cli, docker_exec=None)
    with pytest.raises(RuntimeError, match="docker run failed"):
        asyncio.run(launcher.start(_scenario(), "run-y"))


# ---------------------------------------------------------------------------
# Background traffic (TrafficFeeder)
# ---------------------------------------------------------------------------


class _ListProducer:
    def __init__(self, fail: bool = False) -> None:
        self.events: list = []
        self._fail = fail

    async def emit(self, event) -> None:  # noqa: ANN001
        if self._fail:
            raise RuntimeError("kafka down")
        self.events.append(event)


def test_traffic_feeder_emits_isolated_prompts_until_stopped() -> None:
    async def go() -> tuple[int, _ListProducer]:
        producer = _ListProducer()
        feeder = TrafficFeeder(producer, interval_sec=0.01)
        feeder.start()
        await asyncio.sleep(0.08)
        return await feeder.stop(), producer

    sent, producer = asyncio.run(go())
    assert sent >= 2 and sent == len(producer.events)
    assert all(e.event_type == "PROMPT_SENT" for e in producer.events)
    # Never a scored session id.
    assert all(e.session_id.startswith("traffic-") for e in producer.events)


def test_traffic_feeder_survives_emit_failures() -> None:
    async def go() -> int:
        feeder = TrafficFeeder(_ListProducer(fail=True), interval_sec=0.01)
        feeder.start()
        await asyncio.sleep(0.04)
        return await feeder.stop()

    assert asyncio.run(go()) == 0


def test_traffic_feeder_rejects_bad_interval() -> None:
    with pytest.raises(ValueError, match="interval_sec"):
        TrafficFeeder(_ListProducer(), interval_sec=0)


def test_traffic_meta_is_recorded_with_the_run(tmp_path: Path) -> None:
    result = _go(_ScriptedLLM([_finish()]), _Sandbox(), _scenario())
    result = result.model_copy(update={"events": _shift(result.events, 1800)})
    feeder = TrafficFeeder(_ListProducer(), interval_sec=10)
    feeder.sent = 180
    dist = record_result(
        result, baselines_dir=tmp_path, archive_dir=tmp_path / "runs", traffic=feeder.meta()
    )
    run = dist.runs[0]
    assert run.traffic_interval_sec == 10 and run.traffic_events == 180
    archived = json.loads((tmp_path / "runs" / _SID / "run-1.json").read_text())
    assert archived["traffic_events"] == 180
