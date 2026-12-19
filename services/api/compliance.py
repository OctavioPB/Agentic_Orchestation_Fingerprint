"""Compliance API (Sprint 15, ADR-010): self-identification, fairness, Compliance Pack,
candidate report.

* ``PUT /candidates/{id}/self-identification`` — voluntary sex and race/ethnicity, for the
  fairness monitor only. Write-only: there is deliberately no endpoint that returns one
  candidate's answers; they leave the database only as aggregate statistics.
* ``POST /compliance/fairness/{scenario_id}/run`` / ``GET /compliance/fairness/{scenario_id}``
  — compute and store / read the latest fairness report (the DAG runs it weekly).
* ``GET /compliance/pack/{scenario_id}`` — the Compliance Pack (JSON, or ``?format=markdown``).
* ``GET /sessions/{session_id}/candidate-report`` — the candidate development report (F7),
  for the employer to release to the candidate.
"""

from __future__ import annotations

from typing import Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from services.api.auth import get_current_tenant
from services.api.compliance_repository import (
    latest_report,
    load_audit_records,
    save_report,
    upsert_self_id,
)
from services.api.dependencies import get_db
from services.api.rate_limiter import check_rate_limit
from services.evaluator.candidate_report import CandidateReport, build_candidate_report
from services.evaluator.compliance import CompliancePack, build_compliance_pack
from services.evaluator.fairness import FairnessReport, fairness_report
from services.evaluator.fingerprint import OrchestraFingerprint

logger = structlog.get_logger(__name__)
router = APIRouter(tags=["compliance"])

SexAnswer = Literal["female", "male", "another", "decline"]
RaceAnswer = Literal[
    "hispanic_or_latino",
    "white",
    "black_or_african_american",
    "native_hawaiian_or_pacific_islander",
    "asian",
    "american_indian_or_alaska_native",
    "two_or_more_races",
    "decline",
]


class SelfIdentificationRequest(BaseModel):
    sex: SexAnswer = "decline"
    race_ethnicity: RaceAnswer = "decline"


@router.put("/candidates/{candidate_id}/self-identification", status_code=204)
async def put_self_identification(
    candidate_id: str,
    body: SelfIdentificationRequest,
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Record a candidate's voluntary answers (latest answer wins). Never used in scoring."""
    check_rate_limit(tenant_id)
    found = (
        await db.execute(
            text("SELECT 1 FROM candidates WHERE candidate_id = :cid AND tenant_id = :tid"),
            {"cid": candidate_id, "tid": tenant_id},
        )
    ).fetchone()
    if not found:
        raise HTTPException(status_code=404, detail=f"Candidate {candidate_id!r} not found")
    await upsert_self_id(db, tenant_id, candidate_id, body.sex, body.race_ethnicity)
    logger.info("self_identification_saved", tenant_id=tenant_id)  # no ids, no answers


def _ai_solo_runs(scenario_id: str) -> list:  # type: ignore[type-arg]
    from services.evaluator.baseline import load_distribution  # noqa: PLC0415

    try:
        dist = load_distribution(scenario_id)
    except (FileNotFoundError, ValueError):
        return []
    return list(dist.runs) if dist else []


@router.post("/compliance/fairness/{scenario_id}/run", response_model=FairnessReport)
async def run_fairness(
    scenario_id: str,
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> FairnessReport:
    """Compute the fairness and drift report from current fingerprints and store it."""
    check_rate_limit(tenant_id)
    records = await load_audit_records(db, tenant_id, scenario_id)
    if not records:
        raise HTTPException(status_code=404, detail=f"no fingerprints for {scenario_id!r}")
    report = fairness_report(
        records,
        tenant_id=tenant_id,
        scenario_id=scenario_id,
        baseline_runs=_ai_solo_runs(scenario_id),
    )
    await save_report(db, report)
    logger.info(
        "fairness_report_computed",
        tenant_id=tenant_id,
        scenario_id=scenario_id,
        n=report.n_candidates,
        flags=len(report.flags),
    )
    return report


@router.get("/compliance/fairness/{scenario_id}", response_model=FairnessReport)
async def get_fairness(
    scenario_id: str,
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> FairnessReport:
    check_rate_limit(tenant_id)
    report = await latest_report(db, tenant_id, scenario_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"no fairness report for {scenario_id!r}")
    return report


@router.get("/compliance/pack/{scenario_id}", response_model=CompliancePack)
async def get_compliance_pack(
    scenario_id: str,
    format: Literal["json", "markdown"] = Query("json"),  # noqa: A002
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> CompliancePack | PlainTextResponse:
    check_rate_limit(tenant_id)
    report = await latest_report(db, tenant_id, scenario_id)
    pack = build_compliance_pack(
        tenant_id, scenario_id, report, ai_solo_runs=len(_ai_solo_runs(scenario_id))
    )
    if format == "markdown":
        return PlainTextResponse(pack.markdown, media_type="text/markdown")
    return pack


@router.get("/sessions/{session_id}/candidate-report", response_model=CandidateReport)
async def get_candidate_report(
    session_id: str,
    format: Literal["json", "markdown"] = Query("json"),  # noqa: A002
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> CandidateReport | PlainTextResponse:
    """Candidate-facing development feedback (F7). The employer decides when to release it."""
    from services.api.fingerprint_repository import get_fingerprint  # noqa: PLC0415

    check_rate_limit(tenant_id)
    stored = await get_fingerprint(db, session_id, tenant_id)
    if stored is None:
        raise HTTPException(status_code=404, detail=f"no fingerprint for {session_id!r}")
    fp = OrchestraFingerprint.model_validate(stored)
    report = build_candidate_report(fp)
    if format == "markdown":
        return PlainTextResponse(report.markdown, media_type="text/markdown")
    return report
