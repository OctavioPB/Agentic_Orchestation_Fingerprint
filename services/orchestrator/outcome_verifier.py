"""OutcomeVerifier — runs a scenario's outcome checks in the sandbox at session end (ADR-009).

Called from the teardown DAG (Airflow owns the session lifecycle) before the session is
torn down, so the sandbox container still exists. Each check is a read-only command whose
result is emitted as an ``OUTCOME_CHECKED`` Kafka event. The checks observe system state
(is the incident resolved?), never the candidate's code (CLAUDE.md §10).

Like ``ChaosEngine``, the docker-exec callable and the telemetry producer are injectable so
unit tests run without Docker or Kafka.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog
from pydantic import BaseModel

from services.evaluator.outcome import OutcomeCheck, OutcomeChecks
from services.orchestrator.chaos_engine import DockerExecFn, _default_docker_exec
from services.telemetry.models import OutcomeCheckedPayload, TelemetryEvent

logger = structlog.get_logger(__name__)

_DETAIL_MAX = 200


class CheckResult(BaseModel):
    check_id: str
    passed: bool
    chaos_related: bool
    exit_code: int | None
    detail: str


class OutcomeVerifier:
    def __init__(
        self,
        telemetry_producer: Any | None = None,
        docker_exec: DockerExecFn | None = None,
    ) -> None:
        self._producer = telemetry_producer
        self._docker_exec_fn: DockerExecFn = docker_exec or _default_docker_exec

    async def run(
        self, session_id: str, checks: OutcomeChecks, container_id: str
    ) -> list[CheckResult]:
        """Run every check (sequentially, so they never race each other) and emit results.

        A check that errors or times out is recorded as failed with the reason: a missing
        result would make the session unscoreable, a failed one is honest evidence.
        """
        results: list[CheckResult] = []
        for check in checks.checks:
            result = await self._run_one(check, container_id)
            results.append(result)
            await self._emit(session_id, checks.version, result)
        logger.info(
            "outcome_checks_complete",
            session_id=session_id,
            checks_version=checks.version,
            passed=sum(r.passed for r in results),
            total=len(results),
        )
        return results

    async def _run_one(self, check: OutcomeCheck, container_id: str) -> CheckResult:
        try:
            rc, output = await asyncio.wait_for(
                self._docker_exec_fn(container_id, check.command), timeout=check.timeout_sec
            )
        except TimeoutError:
            return CheckResult(
                check_id=check.check_id,
                passed=False,
                chaos_related=check.chaos_related,
                exit_code=None,
                detail=f"timed out after {check.timeout_sec}s",
            )
        except Exception as exc:  # noqa: BLE001 — any exec failure is a failed check
            return CheckResult(
                check_id=check.check_id,
                passed=False,
                chaos_related=check.chaos_related,
                exit_code=None,
                detail=f"exec error: {exc}"[:_DETAIL_MAX],
            )
        passed, detail = check.evaluate(rc, output)
        return CheckResult(
            check_id=check.check_id,
            passed=passed,
            chaos_related=check.chaos_related,
            exit_code=rc,
            detail=detail[:_DETAIL_MAX],
        )

    async def _emit(self, session_id: str, checks_version: str, result: CheckResult) -> None:
        event = TelemetryEvent.outcome_checked(
            session_id=session_id,
            payload=OutcomeCheckedPayload(
                check_id=result.check_id,
                checks_version=checks_version,
                passed=result.passed,
                chaos_related=result.chaos_related,
                exit_code=result.exit_code,
                detail=result.detail,
            ),
        )
        if self._producer is None:
            return
        try:
            await self._producer.emit(event)
        except Exception as exc:  # noqa: BLE001
            logger.warning("outcome_kafka_emit_failed", error=str(exc), check=result.check_id)
