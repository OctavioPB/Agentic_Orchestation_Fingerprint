"""REST endpoints for session lifecycle management.

Authentication:
- Reads (session status, events, fingerprint) require the tenant's JWT and return 404 for
  another tenant's session, exactly as for a missing one, so ids cannot be probed.
- Lifecycle calls (create, end) also accept the orchestrator's ``X-Service-Key``
  (``get_tenant_or_service``). A tenant may only create sessions for itself.
- Tenant calls are rate-limited per tenant; the orchestrator's service calls are not.
- ``POST /sessions`` honours an ``Idempotency-Key`` header (Sprint 28, ADR-023).
"""

from __future__ import annotations

import asyncio
import os

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from services.api import idempotency, state
from services.api.auth import get_current_tenant, get_tenant_or_service
from services.api.dependencies import get_db
from services.api.models import CreateSessionRequest, EventsResponse, SessionResponse
from services.api.rate_limiter import check_rate_limit
from services.api.session_manager import InvalidTransitionError, SessionState
from services.api.session_repository import upsert_session
from services.telemetry.models import ScenarioEndedPayload, ScenarioStartedPayload, TelemetryEvent

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/sessions", tags=["sessions"])

_SANDBOX_MAX_DURATION_SEC = int(os.getenv("SANDBOX_MAX_DURATION_SEC", "3600"))


# ── Timeout task ───────────────────────────────────────────────────────────────


async def _run_timeout(session_id: str) -> None:
    """Auto-complete a session after SANDBOX_MAX_DURATION_SEC seconds."""
    await asyncio.sleep(_SANDBOX_MAX_DURATION_SEC)
    record = state.session_manager.get(session_id)
    if record is None or record.state == SessionState.COMPLETED:
        return
    try:
        state.session_manager.transition(session_id, SessionState.COMPLETED)
    except InvalidTransitionError:
        return
    if state.producer:
        ended = TelemetryEvent.scenario_ended(
            session_id,
            ScenarioEndedPayload(
                reason="timeout",
                duration_sec=_SANDBOX_MAX_DURATION_SEC,
            ),
        )
        await state.producer.emit(ended)
    state.release_session(session_id, cancel_timeout=False)  # this task is the watchdog
    logger.info("session_auto_completed", session_id=session_id, reason="timeout")


# ── Helpers ────────────────────────────────────────────────────────────────────


def _to_response(record, assignment_id: str | None = None) -> SessionResponse:  # type: ignore[no-untyped-def]
    return SessionResponse(
        session_id=record.session_id,
        candidate_id=record.candidate_id,
        scenario_id=record.scenario_id,
        tenant_id=record.tenant_id,
        state=record.state.value,
        started_at=record.started_at.isoformat(),
        ended_at=record.ended_at.isoformat() if record.ended_at else None,
        assignment_id=assignment_id,
    )


def _owned_record(session_id: str, tenant_id: str):  # type: ignore[no-untyped-def]
    """The in-memory session if it belongs to *tenant_id*, else 404."""
    record = state.session_manager.get(session_id)
    if record is not None and record.tenant_id != tenant_id:
        logger.warning(
            "cross_tenant_session_access_denied", session_id=session_id, caller_tenant=tenant_id
        )
        record = None
    if record is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id!r} not found")
    return record


async def _persist(db: AsyncSession, record) -> None:  # type: ignore[no-untyped-def]
    try:
        await upsert_session(db, record)
    except Exception as exc:
        logger.warning("db_persist_failed", session_id=record.session_id, error=str(exc))


# ── Endpoints ──────────────────────────────────────────────────────────────────


@router.get("", response_model=list[SessionResponse])
async def list_sessions(
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> list[SessionResponse]:
    """List all sessions for the calling tenant, newest first."""
    check_rate_limit(tenant_id)
    result = await db.execute(
        text(
            "SELECT s.session_id, s.candidate_id, s.scenario_id, s.tenant_id, s.state,"
            " s.started_at, s.ended_at, c.name AS candidate_name"
            " FROM sessions s"
            " LEFT JOIN candidates c ON c.candidate_id = s.candidate_id"
            " WHERE s.tenant_id = :tid"
            " ORDER BY s.started_at DESC LIMIT :limit OFFSET :offset"
        ),
        {"tid": tenant_id, "limit": limit, "offset": offset},
    )
    rows = result.fetchall()
    return [
        SessionResponse(
            session_id=r[0],
            candidate_id=r[1],
            scenario_id=r[2],
            tenant_id=r[3],
            state=r[4],
            started_at=r[5].isoformat() if hasattr(r[5], "isoformat") else r[5],
            ended_at=r[6].isoformat() if r[6] and hasattr(r[6], "isoformat") else r[6],
            candidate_name=r[7],
        )
        for r in rows
    ]


@router.post("", response_model=SessionResponse, status_code=201)
async def create_session(
    body: CreateSessionRequest,
    response: Response,
    caller_tenant: str | None = Depends(get_tenant_or_service),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias=idempotency.HEADER),
) -> SessionResponse:
    if caller_tenant is not None and body.tenant_id != caller_tenant:
        logger.warning("cross_tenant_session_create_denied", caller_tenant=caller_tenant)
        raise HTTPException(
            status_code=403, detail="tenant_id does not match the authenticated tenant"
        )
    if caller_tenant is not None:
        check_rate_limit(caller_tenant)
    if idempotency_key is None:
        return await _create_session(body, db)

    # Sprint 28 (ADR-023): a retried request with the same key gets the first response back
    # instead of a second session (and, with a template, a second form used up).
    if not idempotency.valid_key(idempotency_key):
        raise HTTPException(
            status_code=422,
            detail=f"{idempotency.HEADER} must be 1-255 printable ASCII characters",
        )
    try:
        outcome = await idempotency.claim(
            db,
            tenant_id=body.tenant_id,
            key=idempotency_key,
            req_hash=idempotency.request_hash(body),
            candidate_id=body.candidate_id,
        )
    except Exception as exc:
        # Without the store a retry could not be recognised: refuse rather than risk a
        # duplicate session. The client retries with the same key.
        logger.warning("idempotency_store_unavailable", error=str(exc))
        raise HTTPException(
            status_code=503,
            detail="Idempotency store unavailable; retry with the same key",
            headers={"Retry-After": "5"},
        ) from exc
    if isinstance(outcome, idempotency.Replay):
        response.headers["Idempotent-Replayed"] = "true"
        logger.info("session_create_replayed", tenant_id=body.tenant_id)
        return SessionResponse.model_validate_json(outcome.response)
    if isinstance(outcome, idempotency.Mismatch):
        raise HTTPException(
            status_code=422,
            detail=f"{idempotency.HEADER} was already used with a different request body",
        )
    if isinstance(outcome, idempotency.InProgress):
        raise HTTPException(
            status_code=409,
            detail=f"A request with this {idempotency.HEADER} is still in progress",
            headers={"Retry-After": "1"},
        )

    try:
        result = await _create_session(body, db)
    except Exception:
        # Errors are not stored: free the key so a retry after the cause is fixed can run.
        try:
            await db.rollback()
            await idempotency.release(db, tenant_id=body.tenant_id, key=idempotency_key)
        except Exception as exc:  # the claim then expires as abandoned
            logger.warning("idempotency_release_failed", error=str(exc))
        raise
    try:
        await idempotency.complete(
            db,
            tenant_id=body.tenant_id,
            key=idempotency_key,
            session_id=result.session_id,
            response=result.model_dump_json(),
        )
    except Exception as exc:
        # The session exists. A retry within ABANDONED_AFTER gets 409; after that it would
        # start a new session. Logged so the gap is visible.
        logger.warning("idempotency_complete_failed", session_id=result.session_id, error=str(exc))
    return result


async def _create_session(body: CreateSessionRequest, db: AsyncSession) -> SessionResponse:
    # Sprint 26 (ADR-022): a template id is resolved to one of its forms before the session
    # exists, so everything downstream (sandbox, faults, scoring) sees a plain scenario id.
    assignment = None
    if body.template_id is not None:
        from services.api.assignment import choose_form  # noqa: PLC0415

        assignment = await choose_form(
            db,
            tenant_id=body.tenant_id,
            candidate_id=body.candidate_id,
            template_id=body.template_id,
            field_test=body.field_test,
        )
        scenario_id = assignment.scenario_id
    else:
        assert body.scenario_id is not None  # guaranteed by CreateSessionRequest
        scenario_id = body.scenario_id
    record = state.session_manager.create(
        candidate_id=body.candidate_id,
        scenario_id=scenario_id,
        tenant_id=body.tenant_id,
    )
    state.session_manager.transition(record.session_id, SessionState.ACTIVE)

    # Emit SCENARIO_STARTED (best-effort)
    if state.producer:
        started = TelemetryEvent.scenario_started(
            record.session_id,
            ScenarioStartedPayload(
                scenario_id=scenario_id,
                scenario_version="v1",
            ),
        )
        await state.producer.emit(started)

    await _persist(db, record)
    assignment_id = None
    if assignment is not None:
        from services.api.assignment import save_assignment  # noqa: PLC0415

        assignment_id = await save_assignment(db, assignment, record.session_id)

    # Start timeout watchdog
    task: asyncio.Task[None] = asyncio.create_task(
        _run_timeout(record.session_id),
        name=f"timeout:{record.session_id}",
    )
    state.timeout_tasks[record.session_id] = task

    logger.info("session_started", session_id=record.session_id, scenario=scenario_id)
    return _to_response(record, assignment_id)


@router.delete("/{session_id}", response_model=SessionResponse)
async def end_session(
    session_id: str,
    caller_tenant: str | None = Depends(get_tenant_or_service),
    db: AsyncSession = Depends(get_db),
) -> SessionResponse:
    """End a session. A tenant may end only its own sessions; the orchestrator
    (``X-Service-Key``, caller_tenant None) may end any. Another tenant's session answers
    404, like a missing one, so session ids cannot be probed."""
    if caller_tenant is None:
        record = state.session_manager.get(session_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"Session {session_id!r} not found")
    else:
        check_rate_limit(caller_tenant)
        record = _owned_record(session_id, caller_tenant)

    try:
        state.session_manager.transition(session_id, SessionState.COMPLETED)
    except InvalidTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # Cancel the timeout watchdog and drop the session's agents and fault injector.
    state.release_session(session_id)

    if state.producer and record.started_at:
        duration = int(
            (record.ended_at - record.started_at).total_seconds() if record.ended_at else 0
        )
        ended = TelemetryEvent.scenario_ended(
            session_id,
            ScenarioEndedPayload(reason="completed", duration_sec=duration),
        )
        await state.producer.emit(ended)

    await _persist(db, record)
    logger.info("session_ended", session_id=session_id)
    return _to_response(record)


@router.get("/{session_id}", response_model=SessionResponse)
async def get_session(
    session_id: str,
    tenant_id: str = Depends(get_current_tenant),
) -> SessionResponse:
    check_rate_limit(tenant_id)
    return _to_response(_owned_record(session_id, tenant_id))


@router.get("/{session_id}/events", response_model=EventsResponse)
async def get_session_events(
    session_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    tenant_id: str = Depends(get_current_tenant),
) -> EventsResponse:
    """Return paginated session events.

    Event storage (Qdrant + Kafka replay) is implemented in Sprint 6.
    Until then, returns an empty list so the endpoint contract is established.
    """
    check_rate_limit(tenant_id)
    _owned_record(session_id, tenant_id)
    return EventsResponse(
        session_id=session_id,
        events=[],
        total=0,
        offset=offset,
        limit=limit,
    )


@router.get("/{session_id}/fingerprint")
async def get_session_fingerprint(
    session_id: str,
    caller_tenant: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> dict:  # type: ignore[type-arg]
    """Return the assembled OrchestraFingerprint for a session.

    Returns 404 if the fingerprint has not yet been assembled by the Airflow DAG.
    Only the owning tenant may read it; any other caller gets the same 404 as for a
    missing session.
    Responses are cached in-process for 1 hour.
    """
    from services.api.cache import fingerprint_cache
    from services.api.fingerprint_repository import get_fingerprint

    check_rate_limit(caller_tenant)
    record = state.session_manager.get(session_id)
    if record is None:
        row = await db.execute(
            text("SELECT tenant_id FROM sessions WHERE session_id = :sid"),
            {"sid": session_id},
        )
        db_record = row.fetchone()
        if not db_record:
            raise HTTPException(status_code=404, detail=f"Session {session_id!r} not found")
        tenant_id: str = db_record[0]
    else:
        tenant_id = record.tenant_id
    if tenant_id != caller_tenant:
        logger.warning(
            "cross_tenant_session_access_denied", session_id=session_id, caller_tenant=caller_tenant
        )
        raise HTTPException(status_code=404, detail=f"Session {session_id!r} not found")

    cache_key = f"fp:{tenant_id}:{session_id}"
    cached = fingerprint_cache.get(cache_key)
    if cached is not None:
        return cached

    fingerprint = await get_fingerprint(db, session_id, tenant_id)
    if fingerprint is None:
        raise HTTPException(
            status_code=404,
            detail=f"Fingerprint for session {session_id!r} not yet assembled",
        )
    fingerprint_cache.set(cache_key, fingerprint)
    return fingerprint
