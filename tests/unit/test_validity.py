"""Criterion-related validity study (Sprint 17, ADR-013)."""

from __future__ import annotations

import math
import random
from datetime import date, timedelta

import pytest
from pydantic import ValidationError
from tests.unit.psychometric_sim import fingerprint

from services.evaluator.mfrm import DIMENSIONS
from services.evaluator.psychometrics import ScoredSession, build_report
from services.evaluator.validity import (
    COMPOSITE,
    MIN_N_POWERED,
    MIN_N_REPORTED,
    CriterionRecord,
    StudyConfig,
    UtilityInputs,
    correct_criterion_unreliability,
    correct_range_restriction,
    fisher_ci,
    holm,
    pearson,
    predictor_values,
    run_study,
    select_criteria,
    z_of_selected,
)

_D0 = date(2027, 6, 1)


def _coef(report, predictor=COMPOSITE, criterion="performance_rating"):  # type: ignore[no-untyped-def]
    return next(
        c for c in report.coefficients if c.predictor == predictor and c.criterion == criterion
    )


def _cohort(
    n: int,
    *,
    rho: float = 0.5,
    hire_share: float = 1.0,
    select_on_score: bool = False,
    rating_noise_var: float = 0.0,
    seed: int = 11,
) -> tuple[list[ScoredSession], list[CriterionRecord]]:
    """Applicants with six correlated dimension scores; a criterion correlated ``rho`` with
    their composite (mean z), observed with added rater noise; hires are the top share by
    composite (direct range restriction) or a random share."""
    rng = random.Random(seed)
    people = []
    for i in range(n):
        g = rng.gauss(0, 1)
        dims = [0.7 * g + math.sqrt(1 - 0.49) * rng.gauss(0, 1) for _ in DIMENSIONS]
        people.append((f"c{i:04d}", dims))
    # Criterion relates to the *observed* composite, standardised over the applicant pool.
    comps = [sum(d) / len(d) for _, d in people]
    m = sum(comps) / n
    sd = math.sqrt(sum((c - m) ** 2 for c in comps) / (n - 1))
    sessions, scored = [], []
    for (cid, dims), comp in zip(people, comps, strict=True):
        x = (comp - m) / sd
        y = rho * x + math.sqrt(1 - rho * rho) * rng.gauss(0, 1)
        y_obs = y + (rng.gauss(0, math.sqrt(rating_noise_var)) if rating_noise_var else 0.0)
        scores = {d: 0.5 + 0.1 * v for d, v in zip(DIMENSIONS, dims, strict=True)}
        sessions.append(
            ScoredSession(
                candidate_id=cid, scenario_id="scenario_a", fingerprint=fingerprint(scores)
            )
        )
        scored.append((cid, x, y_obs))
    k = round(n * hire_share)
    hired = sorted(scored, key=lambda t: -t[1])[:k] if select_on_score else rng.sample(scored, k)
    records = [
        CriterionRecord(
            candidate_id=cid,
            measured_at=_D0,
            months_since_hire=9,
            performance_rating=y,
            rating_scale_min=-10,
            rating_scale_max=10,
        )
        for cid, _, y in hired
    ]
    return sessions, records


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def test_pearson_and_degenerate_inputs() -> None:
    assert pearson([1, 2, 3, 4], [2, 4, 6, 8]) == pytest.approx(1.0)
    assert pearson([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert pearson([1, 1, 1], [1, 2, 3]) is None
    assert pearson([1, 2], [1, 2]) is None


def test_fisher_ci_brackets_r_and_narrows_with_n() -> None:
    lo, hi = fisher_ci(0.3, 50)
    assert lo < 0.3 < hi
    lo2, hi2 = fisher_ci(0.3, 500)
    assert hi2 - lo2 < hi - lo
    assert fisher_ci(0.3, 103) == pytest.approx((0.114, 0.466), abs=0.002)


def test_holm_matches_hand_computation() -> None:
    assert holm([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.06, 0.06])
    assert holm([0.5, 0.9]) == pytest.approx([1.0, 1.0])


def test_corrections() -> None:
    assert correct_range_restriction(0.3, 1.0) == pytest.approx(0.3)
    # Case II with u = 1.5: .3*1.5 / sqrt(1 + .09*1.25)
    assert correct_range_restriction(0.3, 1.5) == pytest.approx(0.45 / math.sqrt(1.1125))
    assert correct_criterion_unreliability(0.26, 0.52) == pytest.approx(0.26 / math.sqrt(0.52))
    assert z_of_selected(0.5) == pytest.approx(0.7979, abs=1e-4)
    assert z_of_selected(0.2) == pytest.approx(1.3998, abs=1e-4)  # top 20%


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def test_criterion_record_validation() -> None:
    with pytest.raises(ValidationError):
        CriterionRecord(candidate_id="c", measured_at=_D0, months_since_hire=6)
    with pytest.raises(ValidationError):
        CriterionRecord(
            candidate_id="c", measured_at=_D0, months_since_hire=6, performance_rating=6
        )
    with pytest.raises(ValidationError):
        CriterionRecord(
            candidate_id="c",
            measured_at=_D0,
            months_since_hire=6,
            performance_rating=3,
            rating_scale_min=5,
            rating_scale_max=1,
        )


def test_criterion_values_normalise_and_quality_of_hire_needs_two_parts() -> None:
    full = CriterionRecord(
        candidate_id="c",
        measured_at=_D0,
        months_since_hire=12,
        performance_rating=4,
        ramp_achieved=True,
        retained_12m=False,
    )
    v = full.values()
    assert v["performance_rating"] == pytest.approx(0.75)
    assert v["quality_of_hire"] == pytest.approx((0.75 + 1 + 0) / 3)
    only = CriterionRecord(
        candidate_id="c", measured_at=_D0, months_since_hire=12, retained_12m=True
    ).values()
    assert only["quality_of_hire"] is None


def test_select_criteria_keeps_latest_mature_record() -> None:
    recs = [
        CriterionRecord(
            candidate_id="a", measured_at=_D0, months_since_hire=6, performance_rating=2
        ),
        CriterionRecord(
            candidate_id="a",
            measured_at=_D0 + timedelta(days=180),
            months_since_hire=12,
            performance_rating=4,
        ),
        CriterionRecord(
            candidate_id="b", measured_at=_D0, months_since_hire=3, performance_rating=5
        ),
    ]
    chosen, early = select_criteria(recs, min_months=6)
    assert set(chosen) == {"a"}
    assert chosen["a"]["performance_rating"] == pytest.approx(0.75)
    assert early == 1


def test_predictors_are_z_scored_within_scenario() -> None:
    sessions = [
        ScoredSession(
            candidate_id=f"c{i}",
            scenario_id=sid,
            fingerprint=fingerprint({d: base + 0.1 * i for d in DIMENSIONS}, scenario_id=sid),
        )
        for sid, base in (("scenario_a", 0.2), ("scenario_b", 0.5))
        for i in range(5)
    ]
    # c0..c4 take both scenarios: same rank in both, so the mean z is the same z.
    values, source = predictor_values(sessions)
    assert source == "mean_z"
    assert values["c0"][DIMENSIONS[0]] == pytest.approx(values["c0"][COMPOSITE])
    assert values["c2"][DIMENSIONS[0]] == pytest.approx(0.0)
    assert values["c4"][DIMENSIONS[0]] > 1.0


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------


def test_random_hiring_recovers_validity_without_range_correction() -> None:
    sessions, records = _cohort(800, rho=0.5, hire_share=0.5)
    cfg = StudyConfig(criterion_reliability=None)
    c = _coef(run_study(sessions, records, cfg, tenant_id="t"))
    assert c.status == "reported"
    assert c.ci_low is not None and c.ci_high is not None
    assert c.ci_low < 0.5 < c.ci_high
    assert c.r_operational == pytest.approx(c.r, abs=0.06)  # u ≈ 1 under random hiring


def test_range_restriction_correction_recovers_applicant_validity() -> None:
    # The correction roughly doubles sampling error at u ≈ 2, hence the large cohort; the
    # target is the validity in the same applicant pool (same seed, everyone "hired").
    cfg = StudyConfig(criterion_reliability=None)
    sessions, records = _cohort(6000, rho=0.5, hire_share=0.3, select_on_score=True)
    c = _coef(run_study(sessions, records, cfg, tenant_id="t"))
    pool = _coef(run_study(*_cohort(6000, rho=0.5), cfg, tenant_id="t"))
    assert c.r is not None and pool.r is not None
    assert c.r < pool.r - 0.15  # attenuated among hires
    assert c.range_restriction_u is not None and c.range_restriction_u > 1.5
    assert c.r_operational == pytest.approx(pool.r, abs=0.06)
    assert any("Case II" in s for s in c.corrections)


def test_criterion_unreliability_correction_recovers_true_validity() -> None:
    # Rater noise with variance 1 on a unit-variance criterion: r_yy = 0.5.
    sessions, records = _cohort(3000, rho=0.5, hire_share=0.5, rating_noise_var=1.0)
    cfg = StudyConfig(criterion_reliability=0.5)
    c = _coef(run_study(sessions, records, cfg, tenant_id="t"))
    assert c.r == pytest.approx(0.5 * math.sqrt(0.5), abs=0.05)
    assert c.r_operational == pytest.approx(0.5, abs=0.07)


def test_concurrent_design_skips_range_correction_and_says_so() -> None:
    sessions, records = _cohort(1000, rho=0.5, hire_share=0.3, select_on_score=True)
    report = run_study(
        sessions,
        records,
        StudyConfig(design="concurrent", criterion_reliability=None),
        tenant_id="t",
    )
    c = _coef(report)
    assert c.range_restriction_u is None
    assert c.r_operational == pytest.approx(c.r)
    assert any("Concurrent design" in n for n in report.notes)


def test_dimension_correlations_reflect_shared_factor() -> None:
    sessions, records = _cohort(600)
    report = run_study(sessions, records, StudyConfig(), tenant_id="t")
    assert len(report.dimension_correlations) == 15
    for dc in report.dimension_correlations:
        assert dc.r == pytest.approx(0.49, abs=0.1)  # loadings 0.7 × 0.7


# ---------------------------------------------------------------------------
# Gates, counts and the family of tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hires", "status"),
    [
        (MIN_N_REPORTED - 1, "insufficient_data"),
        (MIN_N_REPORTED, "underpowered"),
        (MIN_N_POWERED, "reported"),
    ],
)
def test_sample_size_gates(hires: int, status: str) -> None:
    sessions, records = _cohort(400)
    report = run_study(sessions, records[:hires], StudyConfig(), tenant_id="t")
    c = _coef(report)
    assert c.n == hires
    assert c.status == status
    if status == "insufficient_data":
        assert c.r is None and c.p_value is None
        assert any("no coefficient is reported" in n for n in report.notes)
    else:
        assert c.r is not None


def test_counts_unlinked_and_too_early_records() -> None:
    sessions, records = _cohort(100)
    extra = [
        CriterionRecord(
            candidate_id="stranger", measured_at=_D0, months_since_hire=9, performance_rating=3
        ),
        CriterionRecord(
            candidate_id="c0000",
            measured_at=_D0 + timedelta(days=1),
            months_since_hire=2,
            performance_rating=3,
        ),
        CriterionRecord(
            candidate_id="newbie", measured_at=_D0, months_since_hire=1, retained_12m=True
        ),
    ]
    report = run_study(sessions, records + extra, StudyConfig(), tenant_id="t")
    assert report.n_assessed == 100
    assert report.n_with_criteria == 100
    assert report.n_unlinked == 1
    assert report.n_too_early == 1  # c0000 still has a mature record


def test_holm_adjusts_every_tested_coefficient() -> None:
    sessions, records = _cohort(300)
    report = run_study(sessions, records, StudyConfig(), tenant_id="t")
    tested = [c for c in report.coefficients if c.p_value is not None]
    assert tested
    for c in tested:
        assert c.p_holm is not None and c.p_holm >= c.p_value


def test_report_holds_no_candidate_ids() -> None:
    sessions, records = _cohort(120)
    body = run_study(sessions, records, StudyConfig(), tenant_id="t").model_dump_json()
    assert "c0001" not in body


def test_composite_uses_mfrm_theta_when_calibrated() -> None:
    sessions, records = _cohort(150)
    calibration = build_report(sessions, tenant_id="t").mfrm
    assert calibration.status != "insufficient_data"
    report = run_study(sessions, records, StudyConfig(), tenant_id="t", calibration=calibration)
    assert report.composite_source == "mfrm_theta"
    c = _coef(report)
    assert c.r is not None and c.r > 0.2


# ---------------------------------------------------------------------------
# Utility
# ---------------------------------------------------------------------------


def test_utility_uses_operational_validity_of_the_composite() -> None:
    sessions, records = _cohort(800, rho=0.5, hire_share=0.5)
    inputs = UtilityInputs(
        sd_y=60_000, selection_ratio=0.5, tenure_years=2.5, n_hired=10, cost_per_assessment=40
    )
    report = run_study(sessions, records, StudyConfig(utility=inputs), tenant_id="t")
    u = report.utility
    assert u is not None
    c = _coef(report)
    assert u.validity == c.r_operational
    assert u.n_assessed == 20
    expected = c.r_operational * 60_000 * z_of_selected(0.5) * 2.5 * 10 - 40 * 20
    assert u.delta_u == pytest.approx(expected)
    assert u.delta_u_low < u.delta_u < u.delta_u_high
    assert u.per_hire == pytest.approx(expected / 10)


def test_no_utility_without_a_reportable_composite() -> None:
    sessions, records = _cohort(100)
    inputs = UtilityInputs(
        sd_y=1, selection_ratio=0.5, tenure_years=1, n_hired=1, cost_per_assessment=0
    )
    report = run_study(sessions, records[:10], StudyConfig(utility=inputs), tenant_id="t")
    assert report.utility is None
