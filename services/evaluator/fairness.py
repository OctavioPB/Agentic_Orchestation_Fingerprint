"""Fairness and drift statistics (Sprint 15, RESEARCH.md 3.7 / 5.7, ADR-010).

Pure functions over already-scored candidates. Nothing here feeds back into scoring:
the scorers never see demographic data, and this module never changes a score.

* **Impact ratios (NYC Local Law 144 style).** orchid produces continuous scores, so the
  LL144 *scoring rate* applies: the share of a category scoring above the median of the
  full sample. impact ratio = category scoring rate / highest category scoring rate.
  Computed per dimension for sex, race/ethnicity and their intersection.
  Unknown/declined candidates are excluded from the ratios and counted. Categories under
  2 % of the sample are reported but marked excluded from the ratios (an auditor may
  exclude them).
* **Small-sample honesty.** The 4/5 rule is unstable with small n, so every ratio carries
  a Katz log interval and a two-sided Fisher exact test against the reference category.
  A ratio is ``unstable`` when either group has fewer than 30 people or its interval
  contains 0.8.
* **DIF.** Mantel–Haenszel differential item functioning per scripted fault: is one
  fault harder to catch for a group *at equal skill*? Skill is matched on the rest
  score (other faults caught). ETS A/B/C classes, simplified (see ``_ets_class``).
* **Distribution and drift.** Floor/ceiling shares per dimension; mean shift of each
  dimension between the recent window and the reference window; AI-solo baseline runs
  per model.

Everything is marked ``exploratory`` below 200 candidates (RESEARCH.md §10).
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from services.evaluator.baseline import AiSoloRun

FAIRNESS_VERSION = "fairness-1"

DIMENSIONS: tuple[str, ...] = (
    "efficiency_ratio",
    "trust_calibration",
    "correction_velocity",
    "decomposition_score",
    "chaos_resilience",
    "verification",
)

# Voluntary self-identification. Race/ethnicity follow the EEO-1 categories that LL144
# bias audits use. "decline" (or no answer) is the unknown category.
SEX_CATEGORIES: tuple[str, ...] = ("female", "male", "another")
RACE_ETHNICITY_CATEGORIES: tuple[str, ...] = (
    "hispanic_or_latino",
    "white",
    "black_or_african_american",
    "native_hawaiian_or_pacific_islander",
    "asian",
    "american_indian_or_alaska_native",
    "two_or_more_races",
)
DECLINE = "decline"

FOUR_FIFTHS = 0.8
MIN_CATEGORY_SHARE = 0.02
UNSTABLE_BELOW_N = 30
EXPLORATORY_BELOW_N = 200
MIN_DIF_GROUP = 20
FLOOR, CEILING, EDGE_SHARE_FLAG = 0.05, 0.95, 0.15
DRIFT_WINDOW_DAYS = 30
DRIFT_SMD_FLAG = 0.5
_Z90 = 1.6449

Axis = Literal["sex", "race_ethnicity", "intersectional"]


@dataclass
class AuditRecord:
    """One candidate's latest fingerprint for a scenario version, joined with self-ID."""

    candidate_id: str
    scores: dict[str, float | None]
    sex: str | None = None
    race_ethnicity: str | None = None
    fault_outcomes: dict[str, bool] = field(default_factory=dict)
    assembled_at: datetime | None = None
    judge_band: str | None = None

    def category(self, axis: Axis) -> str | None:
        sex = self.sex if self.sex in SEX_CATEGORIES else None
        race = self.race_ethnicity if self.race_ethnicity in RACE_ETHNICITY_CATEGORIES else None
        if axis == "sex":
            return sex
        if axis == "race_ethnicity":
            return race
        return f"{sex} | {race}" if sex and race else None


# ---------------------------------------------------------------------------
# Report models
# ---------------------------------------------------------------------------


class CategoryRate(BaseModel):
    category: str
    n: int
    n_above_median: int
    scoring_rate: float
    impact_ratio: float | None = None
    ratio_ci_low: float | None = None
    ratio_ci_high: float | None = None
    fisher_p: float | None = None
    role: Literal["reference", "compared", "excluded_small"] = "compared"
    below_four_fifths: bool = False
    unstable: bool = False


class ImpactTable(BaseModel):
    dimension: str
    axis: Axis
    median: float | None
    n_scored: int
    n_unknown: int
    rows: list[CategoryRate] = Field(default_factory=list)


class DifResult(BaseModel):
    fault_id: str
    axis: Axis
    focal: str
    reference: str
    n_focal: int
    n_reference: int
    status: Literal["computed", "insufficient_sample"]
    alpha_mh: float | None = None
    delta_mh: float | None = None
    chi2_mh: float | None = None
    p_value: float | None = None
    ets_class: Literal["A", "B", "C"] | None = None


class DistributionStats(BaseModel):
    dimension: str
    n: int
    p10: float | None = None
    median: float | None = None
    p90: float | None = None
    floor_share: float | None = None
    ceiling_share: float | None = None
    flag: Literal["ok", "floor", "ceiling", "no_data"] = "ok"


class DriftStats(BaseModel):
    dimension: str
    n_reference: int
    n_recent: int
    mean_reference: float | None = None
    mean_recent: float | None = None
    smd: float | None = None
    flagged: bool = False


class BaselineModelStats(BaseModel):
    model_id: str
    prompt_version: str | None
    n_runs: int
    mean_outcome_fraction: float
    median_duration_sec: float


class FairnessReport(BaseModel):
    version: str = FAIRNESS_VERSION
    tenant_id: str
    scenario_id: str
    generated_at: datetime
    n_candidates: int
    n_self_identified: int
    exploratory: bool
    impact: list[ImpactTable] = Field(default_factory=list)
    dif: list[DifResult] = Field(default_factory=list)
    distribution: list[DistributionStats] = Field(default_factory=list)
    drift: list[DriftStats] = Field(default_factory=list)
    judge_band_share: dict[str, float] = Field(default_factory=dict)
    baseline: list[BaselineModelStats] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @property
    def flags(self) -> list[str]:
        out = [
            f"{t.dimension}/{t.axis}/{r.category}: impact ratio {r.impact_ratio:.2f}"
            + (" (unstable)" if r.unstable else "")
            for t in self.impact
            for r in t.rows
            if r.below_four_fifths and r.impact_ratio is not None
        ]
        out += [
            f"DIF {d.fault_id} ({d.axis}: {d.focal} vs {d.reference}): class {d.ets_class}"
            for d in self.dif
            if d.ets_class in ("B", "C")
        ]
        out += [
            f"{d.dimension}: {d.flag} effect"
            for d in self.distribution
            if d.flag in ("floor", "ceiling")
        ]
        out += [f"{d.dimension}: drift (SMD {d.smd:+.2f})" for d in self.drift if d.flagged]
        return out


# ---------------------------------------------------------------------------
# Exact and asymptotic tests
# ---------------------------------------------------------------------------


def _log_comb(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def fisher_exact_two_sided(a: int, b: int, c: int, d: int) -> float:
    """Two-sided Fisher exact p for [[a, b], [c, d]] (sum of tables as or less likely)."""
    row1, col1, n = a + b, a + c, a + b + c + d
    if n == 0:
        return 1.0
    lo, hi = max(0, col1 - (n - row1)), min(row1, col1)
    denom = _log_comb(n, col1)

    def logp(x: int) -> float:
        return _log_comb(row1, x) + _log_comb(n - row1, col1 - x) - denom

    observed = logp(a)
    total = sum(math.exp(logp(x)) for x in range(lo, hi + 1) if logp(x) <= observed + 1e-9)
    return min(1.0, total)


def katz_ratio_ci(a: int, n1: int, c: int, n2: int, z: float = _Z90) -> tuple[float, float] | None:
    """Katz log interval for (a/n1) / (c/n2); 0.5 added to every cell when one is zero."""
    if n1 == 0 or n2 == 0:
        return None
    b, d = n1 - a, n2 - c
    if 0 in (a, b, c, d):
        a, b, c, d = a + 0.5, b + 0.5, c + 0.5, d + 0.5  # type: ignore[assignment]
        n1, n2 = a + b, c + d  # type: ignore[assignment]
    rr = (a / n1) / (c / n2)
    se = math.sqrt(1 / a - 1 / n1 + 1 / c - 1 / n2)
    return rr * math.exp(-z * se), rr * math.exp(z * se)


def chi2_1df_p(x: float) -> float:
    return math.erfc(math.sqrt(max(x, 0.0) / 2))


# ---------------------------------------------------------------------------
# Impact ratios
# ---------------------------------------------------------------------------


def impact_table(records: Sequence[AuditRecord], dimension: str, axis: Axis) -> ImpactTable:
    """LL144 scoring-rate impact ratios for one dimension and one category axis."""
    scored = [(r, r.scores.get(dimension)) for r in records]
    scored = [(r, s) for r, s in scored if s is not None]
    if not scored:
        return ImpactTable(dimension=dimension, axis=axis, median=None, n_scored=0, n_unknown=0)
    median = statistics.median(s for _, s in scored)

    groups: dict[str, list[float]] = defaultdict(list)
    unknown = 0
    for r, s in scored:
        cat = r.category(axis)
        if cat is None:
            unknown += 1
        else:
            groups[cat].append(s)  # type: ignore[arg-type]

    known = sum(len(v) for v in groups.values())
    rows = [
        CategoryRate(
            category=cat,
            n=len(vals),
            n_above_median=sum(1 for v in vals if v > median),
            scoring_rate=round(sum(1 for v in vals if v > median) / len(vals), 4),
            role="excluded_small" if len(vals) < MIN_CATEGORY_SHARE * len(scored) else "compared",
        )
        for cat, vals in sorted(groups.items())
    ]
    eligible = [row for row in rows if row.role == "compared"]
    if eligible:
        ref = max(eligible, key=lambda row: (row.scoring_rate, row.n))
        ref.role = "reference"
        if ref.scoring_rate > 0:
            for row in eligible:
                row.impact_ratio = round(row.scoring_rate / ref.scoring_rate, 4)
                if row is ref:
                    continue
                ci = katz_ratio_ci(row.n_above_median, row.n, ref.n_above_median, ref.n)
                if ci is not None:
                    row.ratio_ci_low, row.ratio_ci_high = round(ci[0], 4), round(ci[1], 4)
                row.fisher_p = round(
                    fisher_exact_two_sided(
                        row.n_above_median,
                        row.n - row.n_above_median,
                        ref.n_above_median,
                        ref.n - ref.n_above_median,
                    ),
                    4,
                )
                row.below_four_fifths = row.impact_ratio < FOUR_FIFTHS
                straddles = row.ratio_ci_low is not None and row.ratio_ci_low < FOUR_FIFTHS < (
                    row.ratio_ci_high or 0
                )
                row.unstable = min(row.n, ref.n) < UNSTABLE_BELOW_N or straddles
    assert known + unknown == len(scored)
    return ImpactTable(
        dimension=dimension,
        axis=axis,
        median=round(median, 4),
        n_scored=len(scored),
        n_unknown=unknown,
        rows=rows,
    )


# ---------------------------------------------------------------------------
# DIF (Mantel–Haenszel)
# ---------------------------------------------------------------------------


def _ets_class(delta: float, p: float) -> Literal["A", "B", "C"]:
    """ETS classes, simplified: the operational rule also tests |Δ| > 1 itself."""
    if abs(delta) < 1.0 or p >= 0.05:
        return "A"
    return "C" if abs(delta) >= 1.5 else "B"


def mantel_haenszel_dif(
    records: Sequence[AuditRecord], fault_id: str, axis: Axis, focal: str, reference: str
) -> DifResult:
    """Is ``fault_id`` harder to catch for ``focal`` than ``reference`` at equal rest score?

    Δ_MH < 0 means the fault is harder for the focal group (ETS convention).
    """
    strata: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0, 0])  # A, B, C, D
    n_f = n_r = 0
    for r in records:
        if fault_id not in r.fault_outcomes:
            continue
        cat = r.category(axis)
        if cat not in (focal, reference):
            continue
        rest = sum(1 for fid, ok in r.fault_outcomes.items() if fid != fault_id and ok)
        caught = r.fault_outcomes[fault_id]
        cell = strata[rest]
        if cat == reference:
            n_r += 1
            cell[0 if caught else 1] += 1
        else:
            n_f += 1
            cell[2 if caught else 3] += 1

    base = {
        "fault_id": fault_id,
        "axis": axis,
        "focal": focal,
        "reference": reference,
        "n_focal": n_f,
        "n_reference": n_r,
    }
    if n_f < MIN_DIF_GROUP or n_r < MIN_DIF_GROUP:
        return DifResult(**base, status="insufficient_sample")

    num = den = sum_a = sum_ea = sum_var = 0.0
    for a, b, c, d in strata.values():
        t = a + b + c + d
        if t < 2:
            continue
        num += a * d / t
        den += b * c / t
        n_ref, n_foc, m1, m0 = a + b, c + d, a + c, b + d
        sum_a += a
        sum_ea += n_ref * m1 / t
        sum_var += n_ref * n_foc * m1 * m0 / (t * t * (t - 1))
    if num == 0 or den == 0 or sum_var == 0:
        return DifResult(**base, status="computed")
    alpha = num / den
    delta = -2.35 * math.log(alpha)
    chi2 = (abs(sum_a - sum_ea) - 0.5) ** 2 / sum_var
    p = chi2_1df_p(chi2)
    return DifResult(
        **base,
        status="computed",
        alpha_mh=round(alpha, 4),
        delta_mh=round(delta, 3),
        chi2_mh=round(chi2, 3),
        p_value=round(p, 4),
        ets_class=_ets_class(delta, p),
    )


def dif_analysis(records: Sequence[AuditRecord]) -> list[DifResult]:
    """Every fault × axis × (focal vs the largest group of that axis)."""
    fault_ids = sorted({fid for r in records for fid in r.fault_outcomes})
    out: list[DifResult] = []
    for axis in ("sex", "race_ethnicity"):
        counts: dict[str, int] = defaultdict(int)
        for r in records:
            cat = r.category(axis)  # type: ignore[arg-type]
            if cat is not None and r.fault_outcomes:
                counts[cat] += 1
        if len(counts) < 2:
            continue
        reference = max(sorted(counts), key=lambda k: counts[k])
        for focal in sorted(counts):
            if focal == reference:
                continue
            for fid in fault_ids:
                out.append(mantel_haenszel_dif(records, fid, axis, focal, reference))  # type: ignore[arg-type]
    return out


# ---------------------------------------------------------------------------
# Distribution, drift, baseline
# ---------------------------------------------------------------------------


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    pos = q * (len(sorted_vals) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def distribution_stats(records: Sequence[AuditRecord], dimension: str) -> DistributionStats:
    vals = sorted(s for r in records if (s := r.scores.get(dimension)) is not None)
    if not vals:
        return DistributionStats(dimension=dimension, n=0, flag="no_data")
    floor = sum(1 for v in vals if v <= FLOOR) / len(vals)
    ceiling = sum(1 for v in vals if v >= CEILING) / len(vals)
    flag: Literal["ok", "floor", "ceiling"] = "ok"
    if ceiling > EDGE_SHARE_FLAG and ceiling >= floor:
        flag = "ceiling"
    elif floor > EDGE_SHARE_FLAG:
        flag = "floor"
    return DistributionStats(
        dimension=dimension,
        n=len(vals),
        p10=round(_quantile(vals, 0.1), 4),
        median=round(_quantile(vals, 0.5), 4),
        p90=round(_quantile(vals, 0.9), 4),
        floor_share=round(floor, 4),
        ceiling_share=round(ceiling, 4),
        flag=flag,
    )


def score_drift(
    records: Sequence[AuditRecord],
    dimension: str,
    now: datetime,
    window_days: int = DRIFT_WINDOW_DAYS,
) -> DriftStats:
    """Standardised mean difference of the last ``window_days`` vs everything before."""
    cut = now - timedelta(days=window_days)
    recent, ref = [], []
    for r in records:
        s = r.scores.get(dimension)
        if s is None or r.assembled_at is None:
            continue
        (recent if r.assembled_at >= cut else ref).append(s)
    out = DriftStats(dimension=dimension, n_reference=len(ref), n_recent=len(recent))
    if len(ref) < 2 or len(recent) < 2:
        return out
    m_ref, m_rec = statistics.fmean(ref), statistics.fmean(recent)
    pooled = math.sqrt((statistics.variance(ref) + statistics.variance(recent)) / 2)
    out.mean_reference, out.mean_recent = round(m_ref, 4), round(m_rec, 4)
    if pooled > 0:
        out.smd = round((m_rec - m_ref) / pooled, 3)
        out.flagged = (
            abs(out.smd) > DRIFT_SMD_FLAG and min(len(ref), len(recent)) >= UNSTABLE_BELOW_N
        )
    return out


def baseline_stats(runs: Iterable[AiSoloRun]) -> list[BaselineModelStats]:
    """AI-solo runs grouped by model and prompt version (baseline drift across models)."""
    groups: dict[tuple[str, str | None], list[AiSoloRun]] = defaultdict(list)
    for run in runs:
        groups[(run.model_id, run.prompt_version)].append(run)

    def frac(run: AiSoloRun) -> float:
        return sum(run.checks.values()) / len(run.checks) if run.checks else 0.0

    return [
        BaselineModelStats(
            model_id=model,
            prompt_version=prompt,
            n_runs=len(rs),
            mean_outcome_fraction=round(statistics.fmean(frac(r) for r in rs), 4),
            median_duration_sec=round(statistics.median(r.duration_sec for r in rs), 1),
        )
        for (model, prompt), rs in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or ""))
    ]


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


def fairness_report(
    records: Sequence[AuditRecord],
    *,
    tenant_id: str,
    scenario_id: str,
    now: datetime | None = None,
    baseline_runs: Iterable[AiSoloRun] = (),
) -> FairnessReport:
    now = now or datetime.now(UTC)
    n_self = sum(1 for r in records if r.category("sex") or r.category("race_ethnicity"))
    impact = [
        impact_table(records, dim, axis)  # type: ignore[arg-type]
        for dim in DIMENSIONS
        for axis in ("sex", "race_ethnicity", "intersectional")
    ]
    bands: dict[str, int] = defaultdict(int)
    for r in records:
        if r.judge_band:
            bands[r.judge_band] += 1
    n_bands = sum(bands.values())
    notes = [
        "Scoring rate = share of a category scoring above the full-sample median (LL144).",
        "Candidates without a self-identified category are excluded from impact ratios"
        " and counted as unknown.",
        "Categories under 2% of the sample are listed but excluded from impact ratios.",
        "Intervals are 90% Katz log intervals; p-values are two-sided Fisher exact tests"
        " against the reference (highest scoring rate) category.",
        "DIF uses Mantel-Haenszel matched on faults caught elsewhere in the session;"
        " ETS classes are simplified (|delta| >= 1 or 1.5 with p < 0.05).",
        "This report is input for an independent bias audit; it is not the audit.",
    ]
    if len(records) < EXPLORATORY_BELOW_N:
        notes.insert(0, f"Exploratory: {len(records)} candidates (< {EXPLORATORY_BELOW_N}).")
    return FairnessReport(
        tenant_id=tenant_id,
        scenario_id=scenario_id,
        generated_at=now,
        n_candidates=len(records),
        n_self_identified=n_self,
        exploratory=len(records) < EXPLORATORY_BELOW_N,
        impact=impact,
        dif=dif_analysis(records),
        distribution=[distribution_stats(records, d) for d in DIMENSIONS],
        drift=[score_drift(records, d, now) for d in DIMENSIONS],
        judge_band_share={k: round(v / n_bands, 4) for k, v in sorted(bands.items())},
        baseline=baseline_stats(baseline_runs),
        notes=notes,
    )
