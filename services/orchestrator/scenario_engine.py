"""ScenarioEngine — provisions and tears down assessment sessions via the API.

All orchestration logic lives here. Airflow DAGs are thin wrappers that call
``asyncio.run(engine.provision(...))`` and ``asyncio.run(engine.teardown(...))``.
"""

import asyncio
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import structlog
from pydantic import BaseModel, Field

from services.evaluator.agents.faults import FaultScript
from services.evaluator.outcome import OutcomeChecks

logger = structlog.get_logger(__name__)

_SCENARIOS_ROOT = Path(__file__).resolve().parents[2] / "data" / "scenarios"
# Kept for backward compatibility; the engine now searches every version's configs/.
_DEFAULT_SCENARIOS_DIR = _SCENARIOS_ROOT / "v1" / "configs"
_DEFAULT_API_BASE_URL = os.getenv("ORCHID_API_BASE_URL", "http://localhost:8000")

# POST /sessions retries (ADR-023). Every attempt carries the same Idempotency-Key, so a
# retry after a lost response returns the first session instead of creating a second one.
_CREATE_ATTEMPTS = 4
_BACKOFF_BASE_SEC = 0.5
_BACKOFF_CAP_SEC = 10.0
_RETRY_STATUSES = frozenset({502, 503, 504})


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class ChaosConfig(BaseModel):
    type: str
    trigger_at_sec: int
    target: str
    params: dict[str, Any] = Field(default_factory=dict)


class ScenarioConfig(BaseModel):
    scenario_id: str
    name: str
    version: str
    description: str
    chaos_config: ChaosConfig
    sandbox_image: str = "orchid-sandbox:latest"
    scenario_env: dict[str, str] = Field(default_factory=dict)
    expected_resolution_steps: int
    ai_solo_baseline_path: str
    max_duration_sec: int
    workspace_dir: str
    violations_count: int
    # Sprint 11 / ADR-005 — absent in v1 configs, which keep v1 behaviour.
    agent_persona_version: str = "v1"
    sub_agent_temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    agent_fault_script: FaultScript | None = None
    # Sprint 14 / ADR-009 — incident-resolution checks run at session end (v2+ only).
    outcome_checks: OutcomeChecks | None = None


class ProvisionResult(BaseModel):
    session_id: str
    scenario_id: str
    state: str
    started_at: datetime
    config: ScenarioConfig


class TeardownResult(BaseModel):
    session_id: str
    state: str
    ended_at: datetime
    duration_sec: float
    archived_log_path: str | None = None


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class ScenarioEngine:
    """Provisions and tears down orchid assessment sessions.

    Accepts an optional ``http_client`` so tests can inject an
    ``httpx.AsyncClient`` backed by ``ASGITransport`` without running a server.
    """

    def __init__(
        self,
        api_base_url: str = _DEFAULT_API_BASE_URL,
        scenarios_dir: Path | None = None,
        http_client: httpx.AsyncClient | None = None,
        service_key: str | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._api_base_url = api_base_url.rstrip("/")
        # Orchestrator credential for the session lifecycle (X-Service-Key). Defaults to
        # ORCHID_SERVICE_KEY; without it the API rejects teardown with 401.
        self._service_key = (
            service_key if service_key is not None else os.getenv("ORCHID_SERVICE_KEY", "")
        )
        # None → search data/scenarios/*/configs/ (all scenario versions).
        self._scenarios_dir = scenarios_dir
        self._http_client = http_client
        self._sleep = sleep

    # ------------------------------------------------------------------
    # Config loading
    # ------------------------------------------------------------------

    def load_config(self, scenario_id: str) -> ScenarioConfig:
        """Load and validate the scenario config JSON for *scenario_id*."""
        if self._scenarios_dir is not None:
            path = self._scenarios_dir / f"{scenario_id}.json"
        else:
            found = sorted(_SCENARIOS_ROOT.glob(f"*/configs/{scenario_id}.json"))
            path = found[0] if found else _SCENARIOS_ROOT / f"*/configs/{scenario_id}.json"
        if not path.exists():
            raise FileNotFoundError(f"No config found for scenario '{scenario_id}' at {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        return ScenarioConfig.model_validate(raw)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _auth_headers(self) -> dict[str, str]:
        if not self._service_key:
            logger.warning("orchid_service_key_missing", env="ORCHID_SERVICE_KEY")
            return {}
        return {"X-Service-Key": self._service_key}

    async def _create_session(
        self, payload: dict[str, Any], idempotency_key: str | None
    ) -> dict[str, Any]:
        """POST /sessions with an Idempotency-Key, retrying transient failures (ADR-023).

        Retried with the same key: network errors and timeouts, 502/503/504, and 409 with
        ``Retry-After`` (the first request with this key is still running). Not retried:
        any other 4xx, including 409 without ``Retry-After`` (no eligible form)."""
        key = idempotency_key or f"orchestrator-{uuid.uuid4()}"
        headers = {**self._auth_headers(), "Idempotency-Key": key}
        url = f"{self._api_base_url}/sessions"
        async with self._client_ctx() as client:
            for attempt in range(1, _CREATE_ATTEMPTS + 1):
                last = attempt == _CREATE_ATTEMPTS
                try:
                    response = await client.post(url, json=payload, headers=headers, timeout=30.0)
                except httpx.TransportError as exc:
                    if last:
                        raise
                    delay = self._backoff(attempt, None)
                    logger.warning(
                        "session_create_retry",
                        attempt=attempt,
                        error=type(exc).__name__,
                        delay_sec=delay,
                    )
                    await self._sleep(delay)
                    continue
                transient = response.status_code in _RETRY_STATUSES or (
                    response.status_code == 409 and "retry-after" in response.headers
                )
                if transient and not last:
                    delay = self._backoff(attempt, response.headers.get("retry-after"))
                    logger.warning(
                        "session_create_retry",
                        attempt=attempt,
                        status=response.status_code,
                        delay_sec=delay,
                    )
                    await self._sleep(delay)
                    continue
                response.raise_for_status()
                if response.headers.get("idempotent-replayed") == "true":
                    logger.info("session_create_replayed", attempt=attempt)
                return dict(response.json())
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _backoff(attempt: int, retry_after: str | None) -> float:
        if retry_after is not None:
            try:
                return min(max(float(retry_after), 0.0), _BACKOFF_CAP_SEC)
            except ValueError:
                pass  # an HTTP date: fall back to exponential backoff
        return min(_BACKOFF_BASE_SEC * 2 ** (attempt - 1), _BACKOFF_CAP_SEC)

    def _compute_duration(self, started_at: datetime, ended_at: datetime) -> float:
        """Return elapsed seconds between two UTC-aware datetimes."""
        return (ended_at - started_at).total_seconds()

    # ------------------------------------------------------------------
    # Provision
    # ------------------------------------------------------------------

    async def provision(
        self,
        scenario_id: str,
        candidate_id: str,
        tenant_id: str = "default",
        idempotency_key: str | None = None,
    ) -> ProvisionResult:
        """Create and activate a session for *scenario_id*.

        Makes a POST /sessions call to the orchid API. On success returns a
        ``ProvisionResult`` containing the full ``ScenarioConfig``.

        Pass a stable *idempotency_key* (for example the Airflow run id) so that a re-run of
        the caller gets the same session back. Without one, a fresh key still makes this
        call's own retries safe.
        """
        config = self.load_config(scenario_id)
        payload = {
            "candidate_id": candidate_id,
            "scenario_id": scenario_id,
            "tenant_id": tenant_id,
        }

        log = logger.bind(scenario_id=scenario_id, candidate_id=candidate_id)
        log.info("provisioning_session")

        t0 = time.monotonic()
        data = await self._create_session(payload, idempotency_key)
        latency_ms = int((time.monotonic() - t0) * 1000)

        log.info(
            "session_provisioned",
            session_id=data["session_id"],
            state=data["state"],
            latency_ms=latency_ms,
        )

        return ProvisionResult(
            session_id=data["session_id"],
            scenario_id=scenario_id,
            state=data["state"],
            started_at=datetime.fromisoformat(data["started_at"]),
            config=config,
        )

    async def provision_from_template(
        self,
        template_id: str,
        candidate_id: str,
        tenant_id: str = "default",
        field_test: bool = False,
        idempotency_key: str | None = None,
    ) -> ProvisionResult:
        """Create a session on a form of *template_id* chosen by the API (ADR-022).

        The API assigns the form; the config is loaded for the scenario it returns, so the
        sandbox, faults and outcome checks all follow the assigned form."""
        payload = {
            "candidate_id": candidate_id,
            "template_id": template_id,
            "field_test": field_test,
            "tenant_id": tenant_id,
        }
        log = logger.bind(template_id=template_id, candidate_id=candidate_id)
        log.info("provisioning_session_from_template")
        data = await self._create_session(payload, idempotency_key)
        scenario_id = data["scenario_id"]
        log.info(
            "session_provisioned",
            session_id=data["session_id"],
            scenario_id=scenario_id,
            assignment_id=data.get("assignment_id"),
        )
        return ProvisionResult(
            session_id=data["session_id"],
            scenario_id=scenario_id,
            state=data["state"],
            started_at=datetime.fromisoformat(data["started_at"]),
            config=self.load_config(scenario_id),
        )

    # ------------------------------------------------------------------
    # Teardown
    # ------------------------------------------------------------------

    async def teardown(
        self,
        session_id: str,
        archive_dir: Path | None = None,
    ) -> TeardownResult:
        """Complete a session and optionally archive its log.

        Makes a DELETE /sessions/{session_id} call to the orchid API.
        """
        log = logger.bind(session_id=session_id)
        log.info("tearing_down_session")

        async with self._client_ctx() as client:
            t0 = time.monotonic()
            response = await client.delete(
                f"{self._api_base_url}/sessions/{session_id}",
                headers=self._auth_headers(),
                timeout=30.0,
            )
            latency_ms = int((time.monotonic() - t0) * 1000)

        response.raise_for_status()
        data = response.json()

        ended_at = datetime.now(UTC)
        started_at_raw = data.get("started_at")
        if started_at_raw:
            started_at = datetime.fromisoformat(started_at_raw)
            duration_sec = self._compute_duration(started_at, ended_at)
        else:
            duration_sec = 0.0

        archived_log_path: str | None = None
        if archive_dir is not None:
            archive_dir.mkdir(parents=True, exist_ok=True)
            log_file = archive_dir / f"{session_id}.json"
            log_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
            archived_log_path = str(log_file)

        log.info(
            "session_torn_down",
            state=data.get("state"),
            duration_sec=duration_sec,
            latency_ms=latency_ms,
        )

        return TeardownResult(
            session_id=session_id,
            state=data.get("state", "COMPLETED"),
            ended_at=ended_at,
            duration_sec=duration_sec,
            archived_log_path=archived_log_path,
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _client_ctx(self) -> httpx.AsyncClient:
        """Return the injected client if present, else create a new one."""
        if self._http_client is not None:
            return _NullAsyncContextManager(self._http_client)
        return httpx.AsyncClient()


class _NullAsyncContextManager:
    """Wraps an existing ``httpx.AsyncClient`` as an async context manager
    without closing it on exit — the owner manages the lifecycle."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def __aenter__(self) -> httpx.AsyncClient:
        return self._client

    async def __aexit__(self, *_: object) -> None:
        pass
