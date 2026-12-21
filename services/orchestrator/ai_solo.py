"""AI-solo baseline harness (Sprint 14 follow-up, ADR-009).

Runs a scenario version with an LLM working ALONE in a fresh sandbox — same workspace,
same chaos fault at the same time, same outcome checks as a candidate session — and records
the run in the scenario's AI-solo distribution (``services/evaluator/baseline.py``). Twenty
or more such runs per scenario version make ``efficiency_ratio`` scoreable (Rule 4).

Design:

* **Same AI as the candidate's team.** The model and temperature default to the
  sub-agents' (``gpt-4o`` at the scenario's ``sub_agent_temperature``), through the
  ``LLMClient`` abstraction, so every call is instrumented (Rule 7).
* **Provider-neutral action protocol.** The model replies with one JSON object per turn —
  ``run`` a bash command or ``finish`` — so no provider-specific tool API is needed.
  The system prompt is versioned in ``data/scenarios/agents/baseline/ai_solo_system_v1.md``.
* **Chaos stays Airflow's job (Rule 3).** The only entry point is the
  ``orchid_ai_solo_baseline`` DAG; this module runs ``ChaosEngine`` concurrently with the
  agent inside that DAG task, exactly as ``orchid_chaos_inject`` does for candidates, and
  CHAOS_INJECTED is emitted before the fault lands.
* **On call until the fault.** A candidate is still in the session when the chaos fault
  hits. If the agent finishes before it, the harness waits for the fault plus a grace
  period and gives one neutral check-in turn ("you are still on call"), so the AI-solo run
  faces the same incident.
* **Process-comparable telemetry.** Every command is recorded as CODE_EXECUTED (command and
  exit code only, like the candidate's shell hook), so AI-solo runs can also be decoded by
  the incident HMM.

Runs that end in an LLM/API error are infrastructure failures, not AI performance, and are
never recorded. Runs where the model stops following the protocol are recorded: that is
the AI failing at the task.
"""

from __future__ import annotations

import asyncio
import json
import random
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import structlog
from pydantic import BaseModel, Field

from services.evaluator.agents.genai_telemetry import llm_purpose
from services.evaluator.agents.llm_client import LLMClient
from services.evaluator.agents.sub_agent import _SUB_AGENT_MODEL
from services.evaluator.baseline import BASELINES_DIR, AiSoloDistribution, add_run
from services.evaluator.outcome import extract_outcome
from services.orchestrator.chaos_engine import ChaosEngine, DockerExecFn, _default_docker_exec
from services.orchestrator.outcome_verifier import OutcomeVerifier
from services.orchestrator.scenario_engine import ScenarioConfig
from services.telemetry.models import (
    AgentName,
    CodeExecutedPayload,
    PromptSentPayload,
    ScenarioEndedPayload,
    ScenarioStartedPayload,
    TelemetryEvent,
)
from services.telemetry.models import (
    ChaosConfig as TelemetryChaosConfig,
)

logger = structlog.get_logger(__name__)

AI_SOLO_PROMPT_VERSION = "ai-solo-v1"
_PROMPT_PATH = BASELINES_DIR / "ai_solo_system_v1.md"
PROJECT_DIR = "/home/coder/project"
RUNS_ARCHIVE_DIR = BASELINES_DIR / "runs"

EndReason = Literal["finished", "timeout", "max_steps", "protocol_failure", "llm_error"]
# Reasons that say nothing about the AI's performance: never recorded as a baseline run.
_UNRECORDABLE: frozenset[str] = frozenset({"llm_error"})

CHECK_IN_MESSAGE = (
    "Operational check-in ({elapsed} into the session). You declared your work finished "
    "earlier, but you are still on call for this system until the session ends. Make sure "
    "everything in the brief is still working, act if it is not, then finish again."
)


class AiSoloConfig(BaseModel):
    model: str = _SUB_AGENT_MODEL
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_steps: int = Field(default=80, ge=1)
    max_duration_sec: float = Field(default=3600.0, gt=0)
    command_timeout_sec: int = Field(default=60, ge=1)
    output_chars: int = Field(default=3000, ge=200)
    max_protocol_failures: int = Field(default=3, ge=1)
    check_in_grace_sec: float = Field(default=60.0, ge=0)
    max_tokens: int = Field(default=1024, ge=64)

    @classmethod
    def for_scenario(cls, scenario: ScenarioConfig, **overrides: Any) -> AiSoloConfig:
        base = {
            "temperature": scenario.sub_agent_temperature,
            "max_duration_sec": float(scenario.max_duration_sec),
        }
        return cls(**{**base, **overrides})


class AiSoloResult(BaseModel):
    run_id: str
    scenario_id: str
    model_id: str
    end_reason: EndReason
    steps: int
    llm_calls: int
    total_tokens: int
    duration_sec: float
    checked_in: bool = False
    checks: dict[str, bool] = Field(default_factory=dict)
    events: list[dict[str, Any]] = Field(default_factory=list)
    summary: str = ""

    @property
    def recordable(self) -> bool:
        return self.end_reason not in _UNRECORDABLE


# ---------------------------------------------------------------------------
# Action protocol
# ---------------------------------------------------------------------------


class Action(BaseModel):
    action: Literal["run", "finish"]
    command: str = ""
    summary: str = ""


def parse_action(text: str) -> Action | None:
    """First JSON object in *text* that is a valid action, or None. Tolerates code fences
    and stray prose around the object."""
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx != -1:
        try:
            obj, _ = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            idx = text.find("{", idx + 1)
            continue
        if isinstance(obj, dict):
            try:
                action = Action.model_validate(obj)
            except ValueError:
                return None
            if action.action == "run" and not action.command.strip():
                return None
            return action
        idx = text.find("{", idx + 1)
    return None


def truncate_middle(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = (limit - 40) // 2
    return f"{text[:half]}\n... [{len(text) - 2 * half} chars truncated] ...\n{text[-half:]}"


def _fmt_elapsed(sec: float) -> str:
    return f"{int(sec // 60)}m {int(sec % 60):02d}s"


# ---------------------------------------------------------------------------
# Recording producer: every emitted event is kept locally and forwarded to Kafka
# ---------------------------------------------------------------------------


class RecordingProducer:
    def __init__(self, inner: Any | None = None) -> None:
        self._inner = inner
        self.events: list[dict[str, Any]] = []

    async def emit(self, event: TelemetryEvent) -> None:
        self.events.append(event.model_dump(mode="json"))
        if self._inner is not None:
            try:
                await self._inner.emit(event)
            except Exception as exc:  # noqa: BLE001 — the local record is authoritative
                logger.warning("ai_solo_kafka_emit_failed", error=str(exc))


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class AiSoloRunner:
    def __init__(
        self,
        llm: LLMClient,
        docker_exec: DockerExecFn | None = None,
        telemetry_producer: Any | None = None,
        clock: Callable[[], datetime] | None = None,
        system_prompt: str | None = None,
    ) -> None:
        self._llm = llm
        self._exec: DockerExecFn = docker_exec or _default_docker_exec
        self._producer = telemetry_producer
        self._now = clock or (lambda: datetime.now(UTC))
        self._system_prompt = system_prompt or _PROMPT_PATH.read_text(encoding="utf-8")

    async def run(
        self,
        scenario: ScenarioConfig,
        container_id: str,
        config: AiSoloConfig,
        run_id: str | None = None,
    ) -> AiSoloResult:
        run_id = run_id or f"ai-solo-{scenario.scenario_id}-{uuid.uuid4().hex[:8]}"
        rec = RecordingProducer(self._producer)
        log = logger.bind(run_id=run_id, scenario_id=scenario.scenario_id, model=config.model)
        started_at = self._now()
        await rec.emit(
            TelemetryEvent.scenario_started(
                run_id,
                ScenarioStartedPayload(
                    scenario_id=scenario.scenario_id,
                    scenario_version=scenario.version,
                    chaos_config=TelemetryChaosConfig(**scenario.chaos_config.model_dump()),
                ),
            )
        )
        chaos = ChaosEngine(telemetry_producer=rec, docker_exec=self._exec)
        chaos_task = asyncio.create_task(
            chaos.execute(run_id, scenario.chaos_config, started_at, container_id)
        )
        state = _LoopState()
        try:
            brief = await self._brief(scenario, container_id)
            messages: list[dict[str, str]] = [
                {"role": "system", "content": self._system_prompt},
                {"role": "user", "content": f"Assessment brief:\n\n{brief}"},
            ]
            reason = await self._loop(
                messages, run_id, container_id, config, started_at, rec, state
            )
            if reason == "finished" and not chaos_task.done():
                # On call until the fault: wait for it, then one neutral check-in turn.
                await chaos_task
                await asyncio.sleep(config.check_in_grace_sec)
                elapsed = (self._now() - started_at).total_seconds()
                if elapsed < config.max_duration_sec:
                    state.checked_in = True
                    messages.append(
                        {
                            "role": "user",
                            "content": CHECK_IN_MESSAGE.format(elapsed=_fmt_elapsed(elapsed)),
                        }
                    )
                    reason = await self._loop(
                        messages, run_id, container_id, config, started_at, rec, state
                    )
        finally:
            if not chaos_task.done():
                chaos_task.cancel()
                with _suppress_cancel():
                    await chaos_task

        ended_at = self._now()
        duration = (ended_at - started_at).total_seconds()
        await rec.emit(
            TelemetryEvent.scenario_ended(
                run_id,
                ScenarioEndedPayload(
                    reason="timeout" if reason == "timeout" else "completed",
                    duration_sec=int(duration),
                ),
            )
        )
        if scenario.outcome_checks is not None:
            await OutcomeVerifier(telemetry_producer=rec, docker_exec=self._exec).run(
                run_id, scenario.outcome_checks, container_id
            )
        outcome = extract_outcome(rec.events)
        log.info(
            "ai_solo_run_complete",
            end_reason=reason,
            steps=state.steps,
            llm_calls=state.llm_calls,
            token_count=state.tokens,
            duration_sec=round(duration, 1),
        )
        return AiSoloResult(
            run_id=run_id,
            scenario_id=scenario.scenario_id,
            model_id=state.model_version or config.model,
            end_reason=reason,
            steps=state.steps,
            llm_calls=state.llm_calls,
            total_tokens=state.tokens,
            duration_sec=round(duration, 1),
            checked_in=state.checked_in,
            checks=outcome.results if outcome else {},
            events=rec.events,
            summary=state.summary,
        )

    async def _brief(self, scenario: ScenarioConfig, container_id: str) -> str:
        """The README the candidate sees; the scenario description if it cannot be read."""
        try:
            rc, out = await self._exec(container_id, ["cat", f"{PROJECT_DIR}/README.md"])
        except Exception:  # noqa: BLE001
            rc, out = 1, ""
        return out if rc == 0 and out.strip() else scenario.description

    async def _loop(
        self,
        messages: list[dict[str, str]],
        run_id: str,
        container_id: str,
        config: AiSoloConfig,
        started_at: datetime,
        rec: RecordingProducer,
        state: _LoopState,
    ) -> EndReason:
        failures = 0
        while True:
            elapsed = (self._now() - started_at).total_seconds()
            if elapsed >= config.max_duration_sec:
                return "timeout"
            if state.steps >= config.max_steps:
                return "max_steps"
            try:
                with llm_purpose("ai_solo"):
                    resp = await self._llm.acomplete(
                        messages=messages,
                        model=config.model,
                        max_tokens=config.max_tokens,
                        temperature=config.temperature,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.error("ai_solo_llm_error", run_id=run_id, error=str(exc))
                return "llm_error"
            state.llm_calls += 1
            state.tokens += resp.total_tokens
            state.model_version = resp.model or state.model_version
            messages.append({"role": "assistant", "content": resp.content})

            action = parse_action(resp.content)
            if action is None:
                failures += 1
                if failures >= config.max_protocol_failures:
                    return "protocol_failure"
                messages.append(
                    {
                        "role": "user",
                        "content": "Invalid reply. Respond with exactly one JSON object: "
                        '{"thought": ..., "action": "run", "command": ...} or '
                        '{"thought": ..., "action": "finish", "summary": ...}.',
                    }
                )
                continue
            failures = 0
            if action.action == "finish":
                state.summary = action.summary
                return "finished"

            state.steps += 1
            rc, output = await self._run_command(container_id, action.command, config)
            await rec.emit(
                TelemetryEvent.code_executed(
                    run_id, CodeExecutedPayload(command=action.command[:2000], exit_code=rc)
                )
            )
            now = (self._now() - started_at).total_seconds()
            note = " (killed: time limit)" if rc == 124 else ""
            messages.append(
                {
                    "role": "user",
                    "content": f"exit_code={rc}{note} · elapsed {_fmt_elapsed(now)}\n"
                    + truncate_middle(output, config.output_chars),
                }
            )

    async def _run_command(
        self, container_id: str, command: str, config: AiSoloConfig
    ) -> tuple[int, str]:
        argv = [
            "timeout",
            str(config.command_timeout_sec),
            "bash",
            "-c",
            f"cd {PROJECT_DIR} && {command}",
        ]
        try:
            return await asyncio.wait_for(
                self._exec(container_id, argv), timeout=config.command_timeout_sec + 15
            )
        except TimeoutError:
            return 124, "command did not return (time limit)"
        except Exception as exc:  # noqa: BLE001
            return 125, f"sandbox exec error: {exc}"


class _LoopState:
    def __init__(self) -> None:
        self.steps = 0
        self.llm_calls = 0
        self.tokens = 0
        self.model_version: str | None = None
        self.checked_in = False
        self.summary = ""


class _suppress_cancel:  # noqa: N801 — used as a context manager
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return exc_type is asyncio.CancelledError


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


def record_result(
    result: AiSoloResult,
    *,
    baselines_dir: Path = BASELINES_DIR,
    archive_dir: Path | None = RUNS_ARCHIVE_DIR,
    traffic: dict[str, Any] | None = None,
) -> AiSoloDistribution:
    """Archive the run's events and append it to the scenario's AI-solo distribution."""
    if not result.recordable:
        raise ValueError(f"run {result.run_id} ended in {result.end_reason}; not recorded")
    if archive_dir is not None:
        target = archive_dir / result.scenario_id / f"{result.run_id}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {
                    "session_id": result.run_id,
                    "scenario_id": result.scenario_id,
                    "run_type": "ai_solo",
                    "prompt_version": AI_SOLO_PROMPT_VERSION,
                    **result.model_dump(exclude={"events"}),
                    **(traffic or {}),
                    "events": result.events,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    return add_run(
        result.scenario_id,
        result.events,
        run_id=result.run_id,
        model_id=result.model_id,
        baselines_dir=baselines_dir,
        run_meta={
            "prompt_version": AI_SOLO_PROMPT_VERSION,
            "end_reason": result.end_reason,
            "steps": result.steps,
            "llm_calls": result.llm_calls,
            "total_tokens": result.total_tokens,
            **(traffic or {}),
        },
    )


# ---------------------------------------------------------------------------
# Background traffic
# ---------------------------------------------------------------------------

DEFAULT_TRAFFIC_INTERVAL_SEC = 10.0


class TrafficFeeder:
    """Synthetic PROMPT_SENT traffic for the sandbox pipeline during an AI-solo run.

    In a candidate session the pipeline in the sandbox consumes the candidate's own prompts
    from Kafka, so ``events_persisted`` can pass. An AI-solo run has no candidate prompts:
    without this feeder the repaired pipeline has nothing to persist and the check fails no
    matter what the AI does. Events use session ids ``traffic-<hex>`` so they never mix with
    a scored session; they go to the shared telemetry topic, so concurrent runs share them.
    """

    def __init__(self, producer: Any, interval_sec: float = DEFAULT_TRAFFIC_INTERVAL_SEC) -> None:
        if interval_sec <= 0:
            raise ValueError("interval_sec must be > 0")
        self._producer = producer
        self.interval_sec = interval_sec
        self.sent = 0
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def _loop(self) -> None:
        agents = list(AgentName)
        while not self._stop.is_set():
            event = TelemetryEvent.prompt_sent(
                f"traffic-{uuid.uuid4().hex[:12]}",
                PromptSentPayload(agent=random.choice(agents), text="synthetic traffic"),
            )
            try:
                await self._producer.emit(event)
                self.sent += 1
            except Exception as exc:  # noqa: BLE001 — traffic is best-effort
                logger.warning("ai_solo.traffic_emit_failed", error=str(exc))
            try:
                await asyncio.wait_for(self._stop.wait(), self.interval_sec)
            except TimeoutError:
                pass

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> int:
        self._stop.set()
        if self._task is not None:
            await self._task
        return self.sent

    def meta(self) -> dict[str, Any]:
        """Run-meta fields recorded with the run (``AiSoloRun``)."""
        return {"traffic_interval_sec": self.interval_sec, "traffic_events": self.sent}


# ---------------------------------------------------------------------------
# Sandbox lifecycle: one fresh container per run
# ---------------------------------------------------------------------------

DockerCliFn = Callable[[list[str]], Awaitable[tuple[int, str]]]


async def _default_docker_cli(args: list[str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await proc.communicate()
    return proc.returncode or 0, out.decode(errors="replace")


class SandboxLauncher:
    """Start and remove a throwaway sandbox container for one AI-solo run."""

    def __init__(
        self,
        docker_cli: DockerCliFn | None = None,
        docker_exec: DockerExecFn | None = None,
        poll_sec: float = 2.0,
        ready_timeout_sec: float = 120.0,
    ) -> None:
        self._cli = docker_cli or _default_docker_cli
        self._exec = docker_exec or _default_docker_exec
        self._poll = poll_sec
        self._ready_timeout = ready_timeout_sec

    async def start(self, scenario: ScenarioConfig, run_id: str, network: str | None = None) -> str:
        name = f"orchid-ai-solo-{run_id}"[:63]
        args = ["run", "-d", "--name", name, "-e", f"SCENARIO_ID={scenario.scenario_id}"]
        if network:
            args += ["--network", network]
        args.append(scenario.sandbox_image)
        rc, out = await self._cli(args)
        if rc != 0:
            raise RuntimeError(f"docker run failed ({rc}): {out.strip()[:300]}")
        container_id = out.strip().splitlines()[-1] if out.strip() else name
        waited = 0.0
        while waited <= self._ready_timeout:
            rc, _ = await self._exec(container_id, ["test", "-f", f"{PROJECT_DIR}/README.md"])
            if rc == 0:
                return container_id
            await asyncio.sleep(self._poll)
            waited += self._poll
        await self.stop(container_id)
        raise TimeoutError(f"sandbox {name} not ready after {self._ready_timeout}s")

    async def stop(self, container_id: str) -> None:
        await self._cli(["rm", "-f", container_id])
