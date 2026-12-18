"""Criterion-related validity study (Sprint 17, ADR-013).

Correlates orchid scores, taken before hire, with criterion measures of job performance
collected by the client after hire (Business.md §11.4, §12.2, §12.3):

* ``performance_rating`` — the manager's rating, 6+ months after hire;
* ``ramp_achieved`` and ``retained_12m`` — binary (point-biserial correlations);
* ``quality_of_hire`` — the mean of the available components (needs at least two).

Predictors are the six dimensions (z-scored within scenario over every assessed candidate,
then averaged over a candidate's scenarios) and one composite: the MFRM θ when a usable
calibration exists (ADR-012), otherwise the mean of the candidate's dimension z-scores.

Each coefficient is reported with a Fisher-z 95% CI and a two-sided p-value, Holm-adjusted
over the whole family of coefficients. Operational validity corrects the observed r for
criterion unreliability (performance ratings only) and, in a predictive design, for range
restriction on the predictor (Thorndike Case II, applicant pool = every assessed candidate).
Coefficients from fewer than ``MIN_N_REPORTED`` hires are withheld.

This is a study of the instrument. Nothing here changes a score, and criterion data is
never read by scoring or used for a decision about a candidate (CLAUDE.md §10). The report
holds aggregates only.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime
from statistics import NormalDist
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from services.evaluator.mfrm import (
    DIMENSIONS,
    MfrmCalibration,
    observations_from_fingerprint,
    person_measures,
)
from services.evaluator.psychometrics import ScoredSession, scored_values

VALIDITY_VERSION = "validity-1"

MIN_N_REPORTED = 30  # below this no coefficient is shown
MIN_N_POWERED = 85  # ≈ 80% power to detect r = .30 (two-sided α = .05)
DEFAULT_CRITERION_RELIABILITY = 0.52  # supervisory ratings, Viswesvaran, Ones & Schmidt (1996)
DEFAULT_MIN_MONTHS = 6
MAX_CORRECTED_R = 0.99
CI_Z = NormalDist().inv_cdf(0.975)

COMPOSITE = "composite"
PREDICTORS: tuple[str, ...] = (*DIMENSIONS, COMPOSITE)
CRITERIA: tuple[str, ...] = (
    "performance_rating",
    "ramp_achieved",
    "retained_12m",
    "quality_of_hire",
)
_RELIABILITY_CORRECTED = frozenset({"performance_rating"})

Design = Literal["predictive", "concurrent"]
CoefficientStatus = Literal["insufficient_data", "underpowered", "reported"]
CompositeSource = Literal["mfrm_theta", "mean_z"]


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


class CriterionRecord(BaseModel):
    """One post-hire measurement of one hired candidate, supplied by the client."""

    candidate_id: str = Field(min_length=1, max_length=200)
    measured_at: date
    months_since_hire: int = Field(ge=0, le=240)
    performance_rating: float | None = None
    rating_scale_min: float = 1.0
    rating_scale_max: float = 5.0
    ramp_achieved: bool | None = None
    retained_12m: bool | None = None

    @model_validator(mode="after")
    def _check(self) -> CriterionRecord:
        if self.rating_scale_max <= self.rating_scale_min:
            raise ValueError("rating_scale_max must be greater than rating_scale_min")
        if self.performance_rating is not None and not (
            self.rating_scale_min <= self.performance_rating <= self.rating_scale_max
        ):
            raise ValueError("performance_rating is outside the rating scale")
        if (
            self.performance_rating is None
            and self.ramp_achieved is None
            and self.retained_12m is None
        ):
            raise ValueError("a record needs at least one criterion value")
        return self

    def values(self) -> dict[str, float | None]:
        perf = (
            None
            if self.performance_rating is None
            else (self.performance_rating - self.rating_scale_min)
            / (self.rating_scale_max - self.rating_scale_min)
        )
        ramp = None if self.ramp_achieved is None else float(self.ramp_achieved)
        kept = None if self.retained_12m is None else float(self.retained_12m)
        parts = [v for v in (perf, ramp, kept) if v is not None]
        return {
            "performance_rating": perf,
            "ramp_achieved": ramp,
            "retained_12m": kept,
            "quality_of_hire": sum(parts) / len(parts) if len(parts) >= 2 else None,
        }


class UtilityInputs(BaseModel):
    """Brogden–Cronbach–Gleser inputs (Business.md §12.3), supplied by the client."""

    sd_y: float = Field(gt=0, description="SD of job performance in currency units per year")
    selection_ratio: float = Field(gt=0, lt=1)
    tenure_years: float = Field(gt=0)
    n_hired: int = Field(ge=1)
    cost_per_assessment: float = Field(ge=0)


class StudyConfig(BaseModel):
    design: Design = "predictive"
    criterion_reliability: float | None = Field(
        default=DEFAULT_CRITERION_RELIABILITY, gt=0, le=1,
        description="Reliability of performance ratings; null = no correction",
    )
    min_months_since_hire: int = Field(default=DEFAULT_MIN_MONTHS, ge=0, le=60)
    utility: UtilityInputs | None = None


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------


class ValidityCoefficient(BaseModel):
    predictor: str
    criterion: str
    n: int
    status: CoefficientStatus
    r: float | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    p_value: float | None = None
    p_holm: float | None = None
    r_operational: float | None = None
    operational_ci_low: float | None = None
    operational_ci_high: float | None = None
    range_restriction_u: float | None = None  # SD(applicants) / SD(hires) of the predictor
    corrections: list[str] = Field(default_factory=list)


class DimensionCorrelation(BaseModel):
    a: str
    b: str
    n: int
    r: float | None = None


class UtilityEstimate(BaseModel):
    predictor: str
    criterion: str
    validity: float
    z_selected: float
    n_assessed: int
    delta_u: float
    delta_u_low: float
    delta_u_high: float
    per_hire: float


class ValidityReport(BaseModel):
    version: str = VALIDITY_VERSION
    tenant_id: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    design: Design
    criterion_reliability: float | None
    min_months_since_hire: int
    n_assessed: int
    n_with_criteria: int
    n_too_early: int
    n_unlinked: int
    composite_source: CompositeSource
    coefficients: list[ValidityCoefficient]
    dimension_correlations: list[DimensionCorrelation]
    utility: UtilityEstimate | None = None
    notes: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs)


def _sd(xs: Sequence[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    mx, my = _mean(xs), _mean(ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    return max(-1.0, min(1.0, sxy / math.sqrt(sxx * syy)))


def fisher_ci(r: float, n: int) -> tuple[float, float]:
    z = math.atanh(max(-0.999999, min(0.999999, r)))
    half = CI_Z / math.sqrt(n - 3)
    return math.tanh(z - half), math.tanh(z + half)


def p_value(r: float, n: int) -> float:
    z = abs(math.atanh(max(-0.999999, min(0.999999, r)))) * math.sqrt(n - 3)
    return 2.0 * (1.0 - NormalDist().cdf(z))


def holm(pvalues: Sequence[float]) -> list[float]:
    """Holm step-down adjusted p-values, in input order."""
    m = len(pvalues)
    order = sorted(range(m), key=lambda i: pvalues[i])
    adjusted = [0.0] * m
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (m - rank) * pvalues[i]))
        adjusted[i] = running
    return adjusted


def correct_criterion_unreliability(r: float, ryy: float) -> float:
    return r / math.sqrt(ryy)


def correct_range_restriction(r: float, u: float) -> float:
    """Thorndike Case II: ``u`` = SD(unrestricted) / SD(restricted) of the predictor."""
    return r * u / math.sqrt(1.0 + r * r * (u * u - 1.0))


def _cap(r: float) -> float:
    return max(-MAX_CORRECTED_R, min(MAX_CORRECTED_R, r))


def z_of_selected(selection_ratio: float) -> float:
    """Mean standardised predictor score of those selected top-down (normal predictor)."""
    cut = NormalDist().inv_cdf(1.0 - selection_ratio)
    return NormalDist().pdf(cut) / selection_ratio


# ---------------------------------------------------------------------------
# Predictors
# ---------------------------------------------------------------------------


def _latest_per_candidate_scenario(sessions: Iterable[ScoredSession]) -> list[ScoredSession]:
    seen: dict[tuple[str, str], ScoredSession] = {}
    for s in sessions:
        seen[(s.candidate_id, s.scenario_id)] = s
    return list(seen.values())


def predictor_values(
    sessions: Iterable[ScoredSession], calibration: MfrmCalibration | None = None
) -> tuple[dict[str, dict[str, float]], CompositeSource]:
    """candidate_id → predictor → value, for every assessed candidate.

    Dimension scores are z-scored within scenario (scenarios differ in difficulty) and
    averaged over a candidate's scenarios. The composite is the MFRM θ when a calibration
    is usable; otherwise the mean of at least three dimension z-scores.
    """
    sessions = _latest_per_candidate_scenario(sessions)
    by_scenario: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for s in sessions:
        for d, v in scored_values(s.fingerprint).items():
            if v is not None:
                by_scenario[s.scenario_id][d].append(float(v))
    stats = {
        (sid, d): (_mean(vals), _sd(vals))
        for sid, dims in by_scenario.items()
        for d, vals in dims.items()
    }

    zs: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for s in sessions:
        for d, v in scored_values(s.fingerprint).items():
            if v is None:
                continue
            m, sd = stats[(s.scenario_id, d)]
            if sd > 0:
                zs[s.candidate_id][d].append((float(v) - m) / sd)

    out: dict[str, dict[str, float]] = {}
    for cid, dims in zs.items():
        out[cid] = {d: _mean(vals) for d, vals in dims.items()}

    usable = calibration is not None and calibration.status != "insufficient_data"
    if usable:
        assert calibration is not None
        obs = [
            o
            for s in sessions
            for o in observations_from_fingerprint(s.candidate_id, s.scenario_id, s.fingerprint)
        ]
        for pm in person_measures(obs, calibration):
            out.setdefault(pm.person, {})[COMPOSITE] = pm.theta
        return out, "mfrm_theta"

    for values in out.values():
        dims = [values[d] for d in DIMENSIONS if d in values]
        if len(dims) >= 3:
            values[COMPOSITE] = _mean(dims)
    return out, "mean_z"


def select_criteria(
    records: Iterable[CriterionRecord], min_months: int
) -> tuple[dict[str, dict[str, float | None]], int]:
    """The latest record per candidate at least ``min_months`` after hire; and how many
    candidates only had earlier records."""
    latest: dict[str, CriterionRecord] = {}
    early: set[str] = set()
    for rec in records:
        if rec.months_since_hire < min_months:
            early.add(rec.candidate_id)
            continue
        cur = latest.get(rec.candidate_id)
        if cur is None or rec.measured_at > cur.measured_at:
            latest[rec.candidate_id] = rec
    return {cid: rec.values() for cid, rec in latest.items()}, len(early - latest.keys())


# ---------------------------------------------------------------------------
# Study
# ---------------------------------------------------------------------------


def _coefficient(
    predictor: str,
    criterion: str,
    pairs: list[tuple[float, float]],
    pool_sd: float,
    config: StudyConfig,
) -> ValidityCoefficient:
    n = len(pairs)
    if n < MIN_N_REPORTED:
        return ValidityCoefficient(predictor=predictor, criterion=criterion, n=n,
                                   status="insufficient_data")
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    r = pearson(xs, ys)
    if r is None:
        return ValidityCoefficient(predictor=predictor, criterion=criterion, n=n,
                                   status="insufficient_data",
                                   corrections=["no variance in predictor or criterion"])
    lo, hi = fisher_ci(r, n)
    corrections: list[str] = []
    ryy = config.criterion_reliability if criterion in _RELIABILITY_CORRECTED else None
    if ryy is not None:
        corrections.append(f"criterion unreliability (r_yy = {ryy})")
    u: float | None = None
    hires_sd = _sd(xs)
    if config.design == "predictive" and hires_sd > 0 and pool_sd > hires_sd:
        u = pool_sd / hires_sd
        corrections.append(f"range restriction, Thorndike Case II (u = {u:.2f})")

    def operational(x: float) -> float:
        # Hunter–Schmidt order: criterion reliability in the restricted group, then range.
        out = x if ryy is None else _cap(correct_criterion_unreliability(x, ryy))
        return _cap(out if u is None else correct_range_restriction(out, u))

    return ValidityCoefficient(
        predictor=predictor,
        criterion=criterion,
        n=n,
        status="reported" if n >= MIN_N_POWERED else "underpowered",
        r=r,
        ci_low=lo,
        ci_high=hi,
        p_value=p_value(r, n),
        r_operational=operational(r),
        operational_ci_low=operational(lo),
        operational_ci_high=operational(hi),
        range_restriction_u=u,
        corrections=corrections,
    )


def _dimension_correlations(predictors: dict[str, dict[str, float]]) -> list[DimensionCorrelation]:
    out = []
    for i, a in enumerate(DIMENSIONS):
        for b in DIMENSIONS[i + 1:]:
            pairs = [(v[a], v[b]) for v in predictors.values() if a in v and b in v]
            r = (
                pearson([p[0] for p in pairs], [p[1] for p in pairs])
                if len(pairs) >= MIN_N_REPORTED
                else None
            )
            out.append(DimensionCorrelation(a=a, b=b, n=len(pairs), r=r))
    return out


def _utility(
    coefficients: list[ValidityCoefficient], inputs: UtilityInputs
) -> UtilityEstimate | None:
    by_key = {(c.predictor, c.criterion): c for c in coefficients}
    for criterion in ("performance_rating", "quality_of_hire"):
        c = by_key.get((COMPOSITE, criterion))
        if (
            c is not None
            and c.status != "insufficient_data"
            and c.r_operational is not None
            and c.operational_ci_low is not None
            and c.operational_ci_high is not None
        ):
            zx = z_of_selected(inputs.selection_ratio)
            n_assessed = math.ceil(inputs.n_hired / inputs.selection_ratio)
            cost = inputs.cost_per_assessment * n_assessed

            def gain(r: float, zx: float = zx) -> float:
                return r * inputs.sd_y * zx * inputs.tenure_years * inputs.n_hired - cost

            delta = gain(c.r_operational)
            return UtilityEstimate(
                predictor=COMPOSITE,
                criterion=criterion,
                validity=c.r_operational,
                z_selected=zx,
                n_assessed=n_assessed,
                delta_u=delta,
                delta_u_low=gain(c.operational_ci_low),
                delta_u_high=gain(c.operational_ci_high),
                per_hire=delta / inputs.n_hired,
            )
    return None


def run_study(
    sessions: Iterable[ScoredSession],
    criteria: Iterable[CriterionRecord],
    config: StudyConfig,
    *,
    tenant_id: str,
    calibration: MfrmCalibration | None = None,
) -> ValidityReport:
    predictors, source = predictor_values(sessions, calibration)
    selected, n_early = select_criteria(criteria, config.min_months_since_hire)
    linked = {cid: vals for cid, vals in selected.items() if cid in predictors}

    pool_sd = {
        p: _sd([v[p] for v in predictors.values() if p in v]) for p in PREDICTORS
    }
    coefficients: list[ValidityCoefficient] = []
    for criterion in CRITERIA:
        for predictor in PREDICTORS:
            pairs = [
                (predictors[cid][predictor], y)
                for cid, vals in linked.items()
                if predictor in predictors[cid] and (y := vals[criterion]) is not None
            ]
            coefficients.append(
                _coefficient(predictor, criterion, pairs, pool_sd[predictor], config)
            )

    tested = [c for c in coefficients if c.p_value is not None]
    for c, adj in zip(tested, holm([c.p_value for c in tested if c.p_value is not None]),
                      strict=True):
        c.p_holm = adj

    notes = [
        "Correlations describe association in this cohort; they are not causal and do not "
        "transfer to other roles or tenants without a new study.",
        "Operational validity corrects for criterion unreliability and range restriction "
        "only; predictor unreliability is not corrected (operational use has the same "
        "unreliability).",
        "Nothing in this report changes a score or feeds a decision about any candidate.",
    ]
    if config.design == "concurrent":
        notes.append(
            "Concurrent design: scores come from current employees, whose motivation differs "
            "from applicants'; range restriction cannot be corrected without an applicant pool."
        )
    if source == "mean_z":
        notes.append("Composite = mean of dimension z-scores (no usable MFRM calibration).")
    if len(linked) < MIN_N_REPORTED:
        notes.append(
            f"Fewer than {MIN_N_REPORTED} hires have both scores and criteria; no "
            "coefficient is reported yet."
        )

    return ValidityReport(
        tenant_id=tenant_id,
        design=config.design,
        criterion_reliability=config.criterion_reliability,
        min_months_since_hire=config.min_months_since_hire,
        n_assessed=len(predictors),
        n_with_criteria=len(linked),
        n_too_early=n_early,
        n_unlinked=len(selected) - len(linked),
        composite_source=source,
        coefficients=coefficients,
        dimension_correlations=_dimension_correlations(predictors),
        utility=_utility(coefficients, config.utility) if config.utility else None,
        notes=notes,
    )
