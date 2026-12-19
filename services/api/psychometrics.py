"""Psychometrics API (Sprint 16, ADR-012): calibrated scale and latent profiles.

* ``POST /psychometrics/calibrate`` — fit the MFRM scale and the per-scenario profiles from
  the tenant's current fingerprints and store the report (the DAG runs it weekly).
* ``GET /psychometrics/calibration`` — the latest report (aggregates only: no candidate ids).
* ``GET /sessions/{session_id}/measurement`` — one session on the calibrated scale (θ,
  posterior SD, percentile) and its soft profile membership. Reported next to the scores,
  never instead of them; ``status`` says when there is no calibration yet.
"""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from services.api.auth import get_current_tenant
from services.api.dependencies import get_db
from services.api.psychometrics_repository import (
    latest_calibration,
    load_sessions,
    save_calibration,
)
from services.api.rate_limiter import check_rate_limit
from services.evaluator.psychometrics import (
    PsychometricReport,
    SessionMeasurement,
    build_report,
    measure_session,
)

logger = structlog.get_logger(__name__)
router = APIRouter(tags=["psychometrics"])


@router.post("/psychometrics/calibrate", response_model=PsychometricReport)
async def run_calibration(
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> PsychometricReport:
    check_rate_limit(tenant_id)
    sessions = await load_sessions(db, tenant_id)
    if not sessions:
        raise HTTPException(status_code=404, detail="no fingerprints for this tenant")
    from services.orchestrator.aig import load_variant_radicals  # noqa: PLC0415

    report = build_report(sessions, tenant_id=tenant_id, variant_radicals=load_variant_radicals())
    await save_calibration(db, report)
    logger.info(
        "psychometric_calibration",
        tenant_id=tenant_id,
        n=report.mfrm.n_persons,
        status=report.mfrm.status,
    )
    return report


@router.get("/psychometrics/calibration", response_model=PsychometricReport)
async def get_calibration(
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> PsychometricReport:
    check_rate_limit(tenant_id)
    report = await latest_calibration(db, tenant_id)
    if report is None:
        raise HTTPException(status_code=404, detail="no psychometric calibration yet")
    return report


@router.get("/sessions/{session_id}/measurement", response_model=SessionMeasurement)
async def get_session_measurement(
    session_id: str,
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> SessionMeasurement:
    from services.api.fingerprint_repository import get_fingerprint  # noqa: PLC0415

    check_rate_limit(tenant_id)
    stored = await get_fingerprint(db, session_id, tenant_id)
    if stored is None:
        raise HTTPException(status_code=404, detail=f"no fingerprint for {session_id!r}")
    report = await latest_calibration(db, tenant_id)
    return measure_session(session_id, stored.get("scenario_id", ""), stored, report)
