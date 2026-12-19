"""Psychometric calibration report (Sprint 16, ADR-012): MFRM scale + latent profiles.

One report per tenant: an MFRM calibration over every scenario (the common logit scale)
and one latent-profile model per scenario version (profiles are not pooled across
scenarios, whose score distributions differ). ``measure_session`` places one fingerprint
on both. Nothing here changes a score.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

from services.evaluator.difficulty import FormsReport, VariantRadicals, forms_reports
from services.evaluator.mfrm import (
    DIMENSIONS,
    MFRM_VERSION,
    MfrmCalibration,
    SessionMeasure,
    calibrate,
    measure_fingerprint,
    observations_from_fingerprint,
)
from services.evaluator.profiles import (
    LPA_VERSION,
    Membership,
    ProfileModel,
    fit_profiles,
    membership,
)

PSYCHOMETRICS_VERSION = f"psychometrics-1 ({MFRM_VERSION}, {LPA_VERSION})"


class ScoredSession(BaseModel):
    """The latest fingerprint of one candidate in one scenario."""

    candidate_id: str
    scenario_id: str
    fingerprint: dict[str, Any]


class PsychometricReport(BaseModel):
    version: str = PSYCHOMETRICS_VERSION
    tenant_id: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    mfrm: MfrmCalibration
    profiles: dict[str, ProfileModel] = Field(default_factory=dict)  # scenario_id → model
    # Sprint 18 (ADR-014): generated variants per template — parallel forms + LLTM.
    forms: dict[str, FormsReport] = Field(default_factory=dict)  # template_id → report


class SessionMeasurement(BaseModel):
    version: str = PSYCHOMETRICS_VERSION
    session_id: str
    scenario_id: str
    calibrated_at: datetime | None = None
    scale: SessionMeasure
    profile: Membership


def scored_values(fp: dict[str, Any]) -> dict[str, float | None]:
    """Scores usable for measurement: ``insufficient_evidence`` dimensions become ``None``."""
    scores = fp.get("scores") or {}
    details = fp.get("score_details") or {}
    return {
        d: (
            None
            if (details.get(d) or {}).get("status") == "insufficient_evidence"
            else scores.get(d)
        )
        for d in DIMENSIONS
    }


def build_report(
    sessions: Iterable[ScoredSession],
    *,
    tenant_id: str,
    variant_radicals: list[VariantRadicals] | None = None,
    **lpa_kwargs: Any,
) -> PsychometricReport:
    sessions = list(sessions)
    obs = [
        o
        for s in sessions
        for o in observations_from_fingerprint(s.candidate_id, s.scenario_id, s.fingerprint)
    ]
    by_scenario: dict[str, dict[str, dict[str, float | None]]] = {}
    for s in sessions:
        by_scenario.setdefault(s.scenario_id, {})[s.candidate_id] = scored_values(s.fingerprint)
    mfrm = calibrate(obs, tenant_id=tenant_id)
    return PsychometricReport(
        tenant_id=tenant_id,
        mfrm=mfrm,
        forms=forms_reports(variant_radicals, mfrm) if variant_radicals else {},
        profiles={
            sid: fit_profiles(vecs, tenant_id=tenant_id, scenario_id=sid, **lpa_kwargs)
            for sid, vecs in sorted(by_scenario.items())
        },
    )


def measure_session(
    session_id: str,
    scenario_id: str,
    fingerprint: dict[str, Any],
    report: PsychometricReport | None,
) -> SessionMeasurement:
    if report is None:
        reason = "no psychometric calibration has been run for this tenant"
        return SessionMeasurement(
            session_id=session_id,
            scenario_id=scenario_id,
            scale=SessionMeasure(status="not_calibrated", reason=reason),
            profile=Membership(status="not_calibrated", reason=reason),
        )
    model = report.profiles.get(scenario_id)
    profile = (
        membership(scored_values(fingerprint), model)
        if model is not None
        else Membership(status="not_calibrated", reason=f"no profile model for {scenario_id}")
    )
    return SessionMeasurement(
        session_id=session_id,
        scenario_id=scenario_id,
        calibrated_at=report.generated_at,
        scale=measure_fingerprint(fingerprint, scenario_id, report.mfrm),
        profile=profile,
    )
