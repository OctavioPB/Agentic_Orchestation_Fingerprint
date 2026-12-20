"""Shadow Agent calibration set and SME agreement report (Sprint 13, F5 MVP, ADR-007).

The calibration set is a fixed, versioned list of candidate prompts
(``data/calibration/shadow/<version>/items.json``). Human SMEs rate them blind in the
Calibration Studio; the Shadow Agent rates the same items offline via
``services.evaluator.judge_audit``. This module compares the two. Pure: no DB or LLM.

Three questions, each answered with Krippendorff's alpha (ordinal):
1. Do the SMEs agree with each other?   (``alpha_sme``: the human ceiling)
2. Does the judge agree with the SMEs?  (``alpha_judge_vs_sme``: judge median vs SME median)
3. Is the judge systematically harsher or more lenient? (``judge_minus_sme``)
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from services.evaluator.reliability import (
    ALPHA_DECISION,
    ALPHA_EXPLORATORY,
    krippendorff_alpha,
    reliability_band,
)

CALIBRATION_ROOT = Path(__file__).resolve().parents[2] / "data" / "calibration" / "shadow"
SUB_DIMENSIONS: tuple[str, ...] = ("clarity", "specificity", "context_richness")

# The report is "ready" for interpretation only once at least this much overlap exists.
MIN_RATERS = 2
MIN_MULTI_RATED_ITEMS = 20

Band = Literal["high", "adequate", "low", "unknown"]


# ---------------------------------------------------------------------------
# Calibration set
# ---------------------------------------------------------------------------


class CalibrationItem(BaseModel):
    item_id: str
    scenario: str
    agent: str
    prompt: str
    # Author intent used only to check the set spans the scale. Never ground truth and
    # never shown to raters or the judge.
    coverage_band: str | None = None


class CalibrationSet(BaseModel):
    version: str
    status: str = "seed"
    description: str = ""
    rubric_version: str
    items: list[CalibrationItem]

    @property
    def item_ids(self) -> list[str]:
        return [i.item_id for i in self.items]


def load_calibration_set(version: str = "v1", root: Path = CALIBRATION_ROOT) -> CalibrationSet:
    path = root / version / "items.json"
    if not path.is_file():
        raise FileNotFoundError(f"calibration set {version!r} not found at {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    cal = CalibrationSet.model_validate(data)
    ids = cal.item_ids
    if len(ids) != len(set(ids)):
        raise ValueError(f"calibration set {version!r} has duplicate item ids")
    return cal


# ---------------------------------------------------------------------------
# Judge runs (written by judge_audit)
# ---------------------------------------------------------------------------


class JudgeRun(BaseModel):
    """The Shadow Agent's ratings of a calibration set, one list of k samples per score."""

    set_version: str
    model_id: str
    rubric_version: str
    prompt_sha256: str
    samples: int
    run_at: str
    # item_id -> sub_dimension -> per-sample ratings
    ratings: dict[str, dict[str, list[float]]]
    audit: dict = Field(default_factory=dict)  # type: ignore[type-arg]

    def medians(self) -> dict[str, dict[str, float]]:
        return {
            item: {d: float(statistics.median(v)) for d, v in by_dim.items() if v}
            for item, by_dim in self.ratings.items()
        }


def judge_run_path(
    version: str, model_id: str, rubric_version: str, root: Path = CALIBRATION_ROOT
) -> Path:
    return root / version / "judge_runs" / f"{model_id}__{rubric_version}.json"


def load_judge_run(
    version: str, model_id: str, rubric_version: str, root: Path = CALIBRATION_ROOT
) -> JudgeRun | None:
    path = judge_run_path(version, model_id, rubric_version, root)
    if not path.is_file():
        return None
    return JudgeRun.model_validate_json(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# SME ratings and the agreement report
# ---------------------------------------------------------------------------


class SmeRating(BaseModel):
    rater_id: str
    item_id: str
    clarity: int = Field(ge=0, le=10)
    specificity: int = Field(ge=0, le=10)
    context_richness: int = Field(ge=0, le=10)


class Agreement(BaseModel):
    alpha: float | None
    band: Band
    n_units: int


class SubDimensionAgreement(BaseModel):
    sub_dimension: str
    sme: Agreement
    judge_vs_sme: Agreement | None
    # Mean of (judge median - SME median) over items both rated, on the 0-10 scale.
    judge_minus_sme: float | None


class ItemComparison(BaseModel):
    item_id: str
    n_raters: int
    sme_median: dict[str, float]
    judge_median: dict[str, float] | None


class JudgeRunSummary(BaseModel):
    model_id: str
    rubric_version: str
    samples: int
    run_at: str
    audit: dict = Field(default_factory=dict)  # type: ignore[type-arg]


class PairwiseCalibrationSummary(BaseModel):
    """The pairwise (Bradley-Terry) audit against the SME consensus, aggregates only (ADR-021).

    No per-item values, so it can be shown to a rater who has not finished rating.
    """

    model_id: str
    anchor_version: str
    run_at: str
    n_comparisons: int
    position_consistency: float | None
    vs_sme_spearman: float | None
    vs_sme_bracket_hit_rate: float | None
    by_sub_dimension: dict[str, float | None] = Field(default_factory=dict)  # rho vs SMEs
    flags: list[str] = Field(default_factory=list)


class CalibrationReport(BaseModel):
    set_version: str
    status: Literal["collecting", "ready"]
    status_reason: str
    n_items: int
    n_raters: int
    n_items_rated: int
    n_items_multi_rated: int
    sme: Agreement
    judge_vs_sme: Agreement | None
    judge_minus_sme: float | None
    by_sub_dimension: list[SubDimensionAgreement]
    judge_run: JudgeRunSummary | None
    thresholds: dict[str, float] = Field(
        default_factory=lambda: {"decision": ALPHA_DECISION, "exploratory": ALPHA_EXPLORATORY}
    )
    items: list[ItemComparison] = Field(default_factory=list)
    pairwise: PairwiseCalibrationSummary | None = None


def sme_medians(cal: CalibrationSet, sme_ratings: list[SmeRating]) -> dict[str, dict[str, float]]:
    """item -> sub-dimension -> median SME rating, for items at least one SME rated."""
    valid = set(cal.item_ids)
    by_item: dict[str, dict[str, SmeRating]] = {}
    for r in sme_ratings:
        if r.item_id in valid:
            by_item.setdefault(r.item_id, {})[r.rater_id] = r
    return {
        item: {
            d: float(statistics.median(getattr(r, d) for r in raters.values()))
            for d in SUB_DIMENSIONS
        }
        for item, raters in by_item.items()
    }


def _agreement(units: list[list[float | None]]) -> Agreement:
    alpha = krippendorff_alpha(units, "ordinal")
    return Agreement(
        alpha=None if alpha is None else round(alpha, 4),
        band=reliability_band(alpha),
        n_units=sum(1 for u in units if sum(v is not None for v in u) >= 2),
    )


def calibration_report(
    cal: CalibrationSet,
    sme_ratings: list[SmeRating],
    judge_run: JudgeRun | None,
    *,
    include_items: bool = True,
    pairwise: PairwiseCalibrationSummary | None = None,
) -> CalibrationReport:
    """Agreement among SMEs and between the Shadow Agent and the SME consensus."""
    valid = set(cal.item_ids)
    # item -> rater -> rating (ratings for unknown items are ignored)
    by_item: dict[str, dict[str, SmeRating]] = {}
    for r in sme_ratings:
        if r.item_id in valid:
            by_item.setdefault(r.item_id, {})[r.rater_id] = r
    raters = sorted({r for by_rater in by_item.values() for r in by_rater})

    judge_medians = judge_run.medians() if judge_run else None

    def sme_units(dims: tuple[str, ...]) -> list[list[float | None]]:
        units: list[list[float | None]] = []
        for item in cal.item_ids:
            by_rater = by_item.get(item, {})
            for d in dims:
                units.append(
                    [float(getattr(by_rater[r], d)) if r in by_rater else None for r in raters]
                )
        return units

    def sme_median(item: str, d: str) -> float | None:
        values = [getattr(r, d) for r in by_item.get(item, {}).values()]
        return float(statistics.median(values)) if values else None

    def judge_pairs(dims: tuple[str, ...]) -> tuple[list[list[float | None]], list[float]]:
        units: list[list[float | None]] = []
        diffs: list[float] = []
        if judge_medians is None:
            return units, diffs
        for item in cal.item_ids:
            for d in dims:
                s = sme_median(item, d)
                j = judge_medians.get(item, {}).get(d)
                if s is not None and j is not None:
                    units.append([s, j])
                    diffs.append(j - s)
        return units, diffs

    def judge_agreement(dims: tuple[str, ...]) -> tuple[Agreement | None, float | None]:
        if judge_medians is None:
            return None, None
        units, diffs = judge_pairs(dims)
        bias = round(statistics.mean(diffs), 4) if diffs else None
        return _agreement(units), bias

    pooled_judge, pooled_bias = judge_agreement(SUB_DIMENSIONS)
    per_dim: list[SubDimensionAgreement] = []
    for d in SUB_DIMENSIONS:
        ja, bias = judge_agreement((d,))
        per_dim.append(
            SubDimensionAgreement(
                sub_dimension=d,
                sme=_agreement(sme_units((d,))),
                judge_vs_sme=ja,
                judge_minus_sme=bias,
            )
        )

    n_rated = sum(1 for i in cal.item_ids if by_item.get(i))
    n_multi = sum(1 for i in cal.item_ids if len(by_item.get(i, {})) >= 2)
    if len(raters) < MIN_RATERS:
        status, reason = "collecting", f"needs at least {MIN_RATERS} SME raters"
    elif n_multi < MIN_MULTI_RATED_ITEMS:
        status, reason = (
            "collecting",
            f"needs at least {MIN_MULTI_RATED_ITEMS} items rated by 2+ SMEs ({n_multi} so far)",
        )
    else:
        status, reason = "ready", "enough overlapping SME ratings to interpret agreement"

    items: list[ItemComparison] = []
    if include_items:
        for item in cal.item_ids:
            if not by_item.get(item):
                continue
            items.append(
                ItemComparison(
                    item_id=item,
                    n_raters=len(by_item[item]),
                    sme_median={d: sme_median(item, d) for d in SUB_DIMENSIONS},  # type: ignore[misc]
                    judge_median=(judge_medians or {}).get(item),
                )
            )

    return CalibrationReport(
        set_version=cal.version,
        status=status,  # type: ignore[arg-type]
        status_reason=reason,
        n_items=len(cal.items),
        n_raters=len(raters),
        n_items_rated=n_rated,
        n_items_multi_rated=n_multi,
        sme=_agreement(sme_units(SUB_DIMENSIONS)),
        judge_vs_sme=pooled_judge,
        judge_minus_sme=pooled_bias,
        by_sub_dimension=per_dim,
        judge_run=(
            JudgeRunSummary(
                model_id=judge_run.model_id,
                rubric_version=judge_run.rubric_version,
                samples=judge_run.samples,
                run_at=judge_run.run_at,
                audit=judge_run.audit,
            )
            if judge_run
            else None
        ),
        items=items,
        pairwise=pairwise,
    )
