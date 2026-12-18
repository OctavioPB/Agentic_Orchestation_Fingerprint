"""Criterion-validity study API (Sprint 17, ADR-013).

* ``PUT|GET /validity/study`` — the study design (predictive / concurrent), criterion
  reliability, minimum months after hire and optional utility inputs.
* ``POST /validity/criteria`` — upload post-hire criterion records (from the HRIS). Records
  for candidates this tenant never assessed are rejected. There is no read-back endpoint:
  the data stays with the study.
* ``DELETE /validity/criteria`` — withdraw every criterion record of the tenant.
* ``POST /validity/analyze`` / ``GET /validity/report`` — run and read the study report
  (aggregates only).

Criterion data is never read by scoring and never shown per candidate (CLAUDE.md §10).
"""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from services.api.auth import get_current_tenant
from services.api.dependencies import get_db
from services.api.psychometrics_repository import latest_calibration, load_sessions
from services.api.rate_limiter import check_rate_limit
from services.api.validity_repository import (
    delete_criteria,
    known_candidates,
    latest_report,
    load_criteria,
    load_study_config,
    save_report,
    save_study_config,
    upsert_criteria,
)
from services.evaluator.validity import CriterionRecord, StudyConfig, ValidityReport, run_study

logger = structlog.get_logger(__name__)
router = APIRouter(tags=["validity"])

MAX_RECORDS_PER_UPLOAD = 5000


class CriterionUpload(BaseModel):
    records: list[CriterionRecord] = Field(min_length=1, max_length=MAX_RECORDS_PER_UPLOAD)


class CriterionUploadResult(BaseModel):
    accepted: int
    rejected_unknown_candidates: list[str]


@router.put("/validity/study", response_model=StudyConfig)
async def put_study(
    body: StudyConfig,
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> StudyConfig:
    check_rate_limit(tenant_id)
    await save_study_config(db, tenant_id, body)
    logger.info("validity_study_configured", tenant_id=tenant_id, design=body.design)
    return body


@router.get("/validity/study", response_model=StudyConfig)
async def get_study(
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> StudyConfig:
    check_rate_limit(tenant_id)
    return await load_study_config(db, tenant_id)


@router.post("/validity/criteria", response_model=CriterionUploadResult)
async def post_criteria(
    body: CriterionUpload,
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> CriterionUploadResult:
    check_rate_limit(tenant_id)
    known = await known_candidates(db, tenant_id, (r.candidate_id for r in body.records))
    accepted = [r for r in body.records if r.candidate_id in known]
    rejected = sorted({r.candidate_id for r in body.records} - known)
    n = await upsert_criteria(db, tenant_id, accepted) if accepted else 0
    # Counts only: criterion values and candidate ids stay out of the logs.
    logger.info("criterion_records_uploaded", tenant_id=tenant_id, accepted=n,
                rejected=len(rejected))
    return CriterionUploadResult(accepted=n, rejected_unknown_candidates=rejected)


@router.delete("/validity/criteria", status_code=204)
async def withdraw_criteria(
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> None:
    check_rate_limit(tenant_id)
    await delete_criteria(db, tenant_id)
    logger.info("criterion_records_withdrawn", tenant_id=tenant_id)


@router.post("/validity/analyze", response_model=ValidityReport)
async def analyze(
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> ValidityReport:
    check_rate_limit(tenant_id)
    sessions = await load_sessions(db, tenant_id)
    if not sessions:
        raise HTTPException(status_code=404, detail="no fingerprints for this tenant")
    calibration = await latest_calibration(db, tenant_id)
    report = run_study(
        sessions,
        await load_criteria(db, tenant_id),
        await load_study_config(db, tenant_id),
        tenant_id=tenant_id,
        calibration=calibration.mfrm if calibration else None,
    )
    await save_report(db, report)
    logger.info("validity_study_run", tenant_id=tenant_id, n=report.n_with_criteria,
                design=report.design)
    return report


@router.get("/validity/report", response_model=ValidityReport)
async def get_report(
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> ValidityReport:
    check_rate_limit(tenant_id)
    report = await latest_report(db, tenant_id)
    if report is None:
        raise HTTPException(status_code=404, detail="no validity report yet")
    return report
