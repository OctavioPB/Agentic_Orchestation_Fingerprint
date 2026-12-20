"""Calibration Studio API (Sprint 13, feature F5 MVP, ADR-007).

A tenant's subject-matter experts rate the fixed calibration prompts on the same 0-10
rubric the Shadow Agent uses. orchid then reports how well the SMEs agree with each other
and with the Shadow Agent (Krippendorff's alpha).

Raters work blind: ``GET /items`` never returns judge scores or the authors' coverage
bands, and per-item judge scores in the report are only returned to a rater who has
finished rating the whole set (or when no rater is named).

Rater ids are pseudonyms chosen by the tenant (e.g. ``sme-01``). Emails are rejected so
no personal data is stored with the ratings.
"""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from services.api.auth import get_current_tenant
from services.api.dependencies import get_db
from services.api.rate_limiter import check_rate_limit
from services.evaluator.calibration import (
    CalibrationReport,
    CalibrationSet,
    PairwiseCalibrationSummary,
    SmeRating,
    calibration_report,
    load_calibration_set,
    load_judge_run,
    sme_medians,
)
from services.evaluator.pairwise import (
    analyze,
    calibration_summary,
    load_anchor_set,
    load_pairwise_run,
)
from services.evaluator.shadow_agent import _SHADOW_MODEL, SHADOW_RUBRIC_VERSION

# Anchors the Calibration Studio's pairwise summary is read for (ADR-021).
PAIRWISE_ANCHOR_SET = "v1"

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/calibration", tags=["calibration"])

_RATER_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"


class CalibrationItemView(BaseModel):
    item_id: str
    scenario: str
    agent: str
    prompt: str


class CalibrationItemsResponse(BaseModel):
    set_version: str
    rubric_version: str
    sub_dimensions: list[str]
    items: list[CalibrationItemView]


class RatingRequest(BaseModel):
    rater_id: str = Field(pattern=_RATER_PATTERN)
    item_id: str
    clarity: int = Field(ge=0, le=10)
    specificity: int = Field(ge=0, le=10)
    context_richness: int = Field(ge=0, le=10)


class RatingsResponse(BaseModel):
    set_version: str
    rater_id: str
    ratings: list[SmeRating]


def _load_set(version: str) -> CalibrationSet:
    try:
        return load_calibration_set(version)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(
            status_code=404, detail=f"calibration set {version!r} not found"
        ) from exc


@router.get("/{version}/items", response_model=CalibrationItemsResponse)
async def list_items(
    version: str,
    tenant_id: str = Depends(get_current_tenant),
) -> CalibrationItemsResponse:
    """The calibration prompts to rate, without any judge score or author label."""
    check_rate_limit(tenant_id)
    cal = _load_set(version)
    return CalibrationItemsResponse(
        set_version=cal.version,
        rubric_version=cal.rubric_version,
        sub_dimensions=["clarity", "specificity", "context_richness"],
        items=[
            CalibrationItemView(
                item_id=i.item_id, scenario=i.scenario, agent=i.agent, prompt=i.prompt
            )
            for i in cal.items
        ],
    )


@router.put("/{version}/ratings", response_model=SmeRating)
async def put_rating(
    version: str,
    body: RatingRequest,
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> SmeRating:
    """Create or replace one SME's rating of one item (latest rating wins)."""
    check_rate_limit(tenant_id)
    cal = _load_set(version)
    if body.item_id not in set(cal.item_ids):
        raise HTTPException(status_code=404, detail=f"unknown item {body.item_id!r}")
    await db.execute(
        text(
            "INSERT INTO calibration_ratings"
            " (tenant_id, set_version, rater_id, item_id,"
            "  clarity, specificity, context_richness, rated_at)"
            " VALUES (:tid, :ver, :rid, :iid, :c, :s, :r, :now)"
            " ON CONFLICT (tenant_id, set_version, rater_id, item_id) DO UPDATE SET"
            "  clarity = EXCLUDED.clarity, specificity = EXCLUDED.specificity,"
            "  context_richness = EXCLUDED.context_richness, rated_at = EXCLUDED.rated_at"
        ),
        {
            "tid": tenant_id,
            "ver": cal.version,
            "rid": body.rater_id,
            "iid": body.item_id,
            "c": body.clarity,
            "s": body.specificity,
            "r": body.context_richness,
            "now": datetime.now(UTC),
        },
    )
    await db.commit()
    logger.info("calibration_rating_saved", tenant_id=tenant_id, set_version=cal.version)
    return SmeRating(**body.model_dump())


async def _tenant_ratings(
    db: AsyncSession, tenant_id: str, version: str, rater_id: str | None = None
) -> list[SmeRating]:
    sql = (
        "SELECT rater_id, item_id, clarity, specificity, context_richness"
        " FROM calibration_ratings WHERE tenant_id = :tid AND set_version = :ver"
    )
    params: dict[str, str] = {"tid": tenant_id, "ver": version}
    if rater_id is not None:
        sql += " AND rater_id = :rid"
        params["rid"] = rater_id
    rows = (await db.execute(text(sql), params)).fetchall()
    return [
        SmeRating(
            rater_id=row[0],
            item_id=row[1],
            clarity=row[2],
            specificity=row[3],
            context_richness=row[4],
        )
        for row in rows
    ]


@router.get("/{version}/ratings", response_model=RatingsResponse)
async def get_ratings(
    version: str,
    rater_id: str = Query(pattern=_RATER_PATTERN),
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> RatingsResponse:
    """One rater's saved ratings, so a rating session can be resumed."""
    check_rate_limit(tenant_id)
    cal = _load_set(version)
    ratings = await _tenant_ratings(db, tenant_id, cal.version, rater_id)
    return RatingsResponse(set_version=cal.version, rater_id=rater_id, ratings=ratings)


@router.get("/{version}/report", response_model=CalibrationReport)
async def get_report(
    version: str,
    rater_id: str | None = Query(default=None, pattern=_RATER_PATTERN),
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> CalibrationReport:
    """SME-SME and Shadow Agent-SME agreement for this tenant.

    Per-item comparisons are withheld from a named rater who has not rated every item,
    so seeing the judge's scores cannot anchor their remaining ratings.
    """
    check_rate_limit(tenant_id)
    cal = _load_set(version)
    ratings = await _tenant_ratings(db, tenant_id, cal.version)
    include_items = True
    if rater_id is not None:
        rated = {r.item_id for r in ratings if r.rater_id == rater_id}
        include_items = rated >= set(cal.item_ids)
    judge = load_judge_run(cal.version, _SHADOW_MODEL, SHADOW_RUBRIC_VERSION)
    return calibration_report(
        cal,
        ratings,
        judge,
        include_items=include_items,
        pairwise=_pairwise_summary(cal, ratings),
    )


def _pairwise_summary(
    cal: CalibrationSet, ratings: list[SmeRating]
) -> PairwiseCalibrationSummary | None:
    """The pairwise audit against this tenant's SME medians, when a run exists."""
    anchors = load_anchor_set(PAIRWISE_ANCHOR_SET)
    run = load_pairwise_run(cal.version, _SHADOW_MODEL, anchors.version)
    if run is None or anchors.rubric_version != cal.rubric_version:
        return None
    report = analyze(run, cal.items, anchors, sme=sme_medians(cal, ratings))
    return calibration_summary(report, run)
