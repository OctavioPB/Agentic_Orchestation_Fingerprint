"""Form assignment API (Sprint 26, ADR-022).

* ``POST /sessions`` with ``template_id`` calls :func:`choose_form` (see ``sessions.py``).
* ``GET /assignment/templates`` — the scenario families a client can ask for.
* ``GET /assignment/templates/{template_id}/pool`` — which forms the candidate could get
  and why the others are excluded. No exposure counts: they are global, so they would
  reveal other tenants' volume.
* ``GET /sessions/{session_id}/assignment`` — the assignment record of one session (public
  part: eligibility, band, seed, chosen form), enough to verify the draw.
"""

from __future__ import annotations

import uuid

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from services.api.auth import get_current_tenant
from services.api.dependencies import get_db
from services.api.psychometrics_repository import latest_calibration
from services.api.rate_limiter import check_rate_limit
from services.orchestrator.assignment import (
    AssignmentRecord,
    FormCalibration,
    FormEligibility,
    NoEligibleFormError,
    TemplateFamily,
    assign,
    eligibility,
    form_calibrations,
    list_templates,
    load_family,
)

logger = structlog.get_logger(__name__)
router = APIRouter(tags=["assignment"])


# ── Repository ────────────────────────────────────────────────────────────────


async def exposure_counts(db: AsyncSession) -> dict[str, int]:
    """Sessions per scenario across all tenants (exposure is a global security concern)."""
    rows = await db.execute(
        text("SELECT scenario_id, COUNT(*) FROM sessions GROUP BY scenario_id"), {}
    )
    return {r[0]: int(r[1]) for r in rows.fetchall()}


async def candidate_history(db: AsyncSession, tenant_id: str, candidate_id: str) -> list[str]:
    rows = await db.execute(
        text("SELECT scenario_id FROM sessions WHERE tenant_id = :tid AND candidate_id = :cid"),
        {"tid": tenant_id, "cid": candidate_id},
    )
    return [r[0] for r in rows.fetchall()]


async def save_assignment(db: AsyncSession, record: AssignmentRecord, session_id: str) -> str:
    assignment_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO form_assignments (assignment_id, tenant_id, candidate_id, session_id,"
            " template_id, scenario_id, version, record)"
            " VALUES (:aid, :tid, :cid, :sid, :tpl, :scn, :ver, :body)"
        ),
        {
            "aid": assignment_id,
            "tid": record.tenant_id,
            "cid": record.candidate_id,
            "sid": session_id,
            "tpl": record.template_id,
            "scn": record.scenario_id,
            "ver": record.version,
            "body": record.model_dump_json(),
        },
    )
    await db.commit()
    return assignment_id


async def get_assignment(
    db: AsyncSession, session_id: str, tenant_id: str
) -> tuple[str, AssignmentRecord] | None:
    row = (
        await db.execute(
            text(
                "SELECT assignment_id, record FROM form_assignments"
                " WHERE session_id = :sid AND tenant_id = :tid"
            ),
            {"sid": session_id, "tid": tenant_id},
        )
    ).fetchone()
    return (row[0], AssignmentRecord.model_validate_json(row[1])) if row else None


# ── Assignment ────────────────────────────────────────────────────────────────


def _family(template_id: str) -> TemplateFamily:
    try:
        return load_family(template_id)
    except (KeyError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=f"Template {template_id!r} not found") from exc


async def _calibrations(
    db: AsyncSession, tenant_id: str, family: TemplateFamily
) -> dict[str, FormCalibration]:
    report = await latest_calibration(db, tenant_id)
    return form_calibrations(family, report.forms.get(family.template_id) if report else None)


async def choose_form(
    db: AsyncSession, *, tenant_id: str, candidate_id: str, template_id: str, field_test: bool
) -> AssignmentRecord:
    family = _family(template_id)
    try:
        record = assign(
            family,
            tenant_id=tenant_id,
            candidate_id=candidate_id,
            history=await candidate_history(db, tenant_id, candidate_id),
            calibrations=await _calibrations(db, tenant_id, family),
            exposure=await exposure_counts(db),
            field_test=field_test,
        )
    except NoEligibleFormError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "message": str(exc),
                "forms": [e.model_dump(mode="json") for e in exc.eligibility],
            },
        ) from exc
    logger.info(
        "form_assigned",
        template_id=template_id,
        scenario_id=record.scenario_id,
        pool=record.pool,
        band=len(record.band),
    )
    return record


# ── Endpoints ─────────────────────────────────────────────────────────────────


class TemplateSummary(BaseModel):
    template_id: str
    parent_scenario_id: str
    n_forms: int


class PoolResponse(BaseModel):
    template_id: str
    field_test: bool
    forms: list[FormEligibility]


@router.get("/assignment/templates", response_model=list[TemplateSummary])
async def get_templates(tenant_id: str = Depends(get_current_tenant)) -> list[TemplateSummary]:
    check_rate_limit(tenant_id)
    out = []
    for tid in list_templates():
        family = _family(tid)
        out.append(
            TemplateSummary(
                template_id=tid,
                parent_scenario_id=family.parent_scenario_id,
                n_forms=len(family.forms),
            )
        )
    return out


@router.get("/assignment/templates/{template_id}/pool", response_model=PoolResponse)
async def get_pool(
    template_id: str,
    candidate_id: str | None = None,
    field_test: bool = False,
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> PoolResponse:
    check_rate_limit(tenant_id)
    family = _family(template_id)
    history = await candidate_history(db, tenant_id, candidate_id) if candidate_id else []
    return PoolResponse(
        template_id=template_id,
        field_test=field_test,
        forms=eligibility(
            family,
            await _calibrations(db, tenant_id, family),
            history,
            field_test=field_test,
        ),
    )


@router.get("/sessions/{session_id}/assignment")
async def get_session_assignment(
    session_id: str,
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    check_rate_limit(tenant_id)
    found = await get_assignment(db, session_id, tenant_id)
    if found is None:
        # Same answer for another tenant's session as for one without an assignment.
        raise HTTPException(status_code=404, detail=f"No assignment for session {session_id!r}")
    assignment_id, record = found
    return {"assignment_id": assignment_id, **record.public()}
