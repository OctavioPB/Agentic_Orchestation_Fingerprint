"""Difficulty model and parallel forms for generated scenario variants (Sprint 18, ADR-014).

Generated variants (``services/orchestrator/aig.py``) of one template get their own
difficulty δ on the MFRM scale (ADR-012). This module turns those into the two answers
AIG needs:

* **Which variants are parallel forms of the parent?** Equivalence test (TOST at 5%):
  a variant is ``parallel`` when the 90% CI of δ_variant − δ_parent lies inside
  ±``EQUIVALENCE_MARGIN`` logits; ``different`` when the 95% CI excludes 0 and the gap is
  larger than the margin; otherwise ``undetermined`` (more data needed).
* **What makes a variant harder?** A linear logistic test model (LLTM; Fischer 1973) in its
  two-step form: a weighted least-squares regression of the variants' δ on their radicals
  (chaos timing, active faults, fault delay) and their domain pack, weighted by 1/SE². It
  predicts the difficulty of variants nobody has taken yet, and tests the *surface
  invariance* assumption: a domain pack whose effect is clearly non-zero is flagged.

Pure Python (no numpy), like the rest of the psychometrics. Nothing here changes a score.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from statistics import NormalDist
from typing import Literal

from pydantic import BaseModel, Field

from services.evaluator.mfrm import MfrmCalibration

DIFFICULTY_VERSION = "lltm-1"
EQUIVALENCE_MARGIN = 0.3  # logits
SURFACE_EFFECT_FLAG = 0.3  # logits
MIN_EXTRA_VARIANTS = 3  # calibrated variants beyond the number of LLTM parameters
REFERENCE_CHAOS_SEC = 1800
_Z90 = NormalDist().inv_cdf(0.95)
_Z95 = NormalDist().inv_cdf(0.975)

FormStatus = Literal["parallel", "different", "undetermined", "not_calibrated"]


class VariantRadicals(BaseModel):
    """The difficulty-relevant description of one scenario (parent or variant)."""

    scenario_id: str
    template_id: str
    domain_pack: str
    chaos_trigger_at_sec: int
    n_faults: int
    fault_turn_offset: int = 0
    is_parent: bool = False


class FormComparison(BaseModel):
    scenario_id: str
    domain_pack: str
    delta: float | None
    se: float | None
    diff_from_parent: float | None = None
    se_diff: float | None = None
    status: FormStatus


class Coefficient(BaseModel):
    name: str
    estimate: float
    se: float
    ci_low: float
    ci_high: float


class DifficultyModel(BaseModel):
    version: str = DIFFICULTY_VERSION
    template_id: str
    status: Literal["fitted", "insufficient_data"]
    reason: str | None = None
    n_variants: int
    reference_pack: str
    coefficients: list[Coefficient] = Field(default_factory=list)
    covariance: list[list[float]] = Field(default_factory=list)
    q_statistic: float | None = None  # residual heterogeneity (≈ df when the model fits)
    df: int | None = None
    flagged_packs: list[str] = Field(default_factory=list)


class FormsReport(BaseModel):
    template_id: str
    parent_scenario_id: str | None
    margin: float = EQUIVALENCE_MARGIN
    forms: list[FormComparison]
    model: DifficultyModel


# ---------------------------------------------------------------------------
# Linear algebra (tiny p)
# ---------------------------------------------------------------------------


def _invert(a: list[list[float]]) -> list[list[float]] | None:
    n = len(a)
    m = [row[:] + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(a)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) < 1e-12:
            return None
        m[col], m[pivot] = m[pivot], m[col]
        p = m[col][col]
        m[col] = [v / p for v in m[col]]
        for r in range(n):
            if r != col and m[r][col] != 0.0:
                f = m[r][col]
                m[r] = [rv - f * cv for rv, cv in zip(m[r], m[col], strict=True)]
    return [row[n:] for row in m]


def wls(
    x: Sequence[Sequence[float]], y: Sequence[float], w: Sequence[float]
) -> tuple[list[float], list[list[float]], float] | None:
    """Weighted least squares with known variances (1/w): β, Cov(β), and Q."""
    p = len(x[0])
    xtwx = [
        [sum(w[k] * x[k][i] * x[k][j] for k in range(len(y))) for j in range(p)] for i in range(p)
    ]
    xtwy = [sum(w[k] * x[k][i] * y[k] for k in range(len(y))) for i in range(p)]
    inv = _invert(xtwx)
    if inv is None:
        return None
    beta = [sum(inv[i][j] * xtwy[j] for j in range(p)) for i in range(p)]
    q = sum(
        w[k] * (y[k] - sum(b * xv for b, xv in zip(beta, x[k], strict=True))) ** 2
        for k in range(len(y))
    )
    return beta, inv, q


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------


def _packs(radicals: Sequence[VariantRadicals]) -> tuple[str, list[str]]:
    parent = next((r.domain_pack for r in radicals if r.is_parent), None)
    packs = sorted({r.domain_pack for r in radicals})
    reference = parent or packs[0]
    return reference, [p for p in packs if p != reference]


def feature_names(reference: str, others: Sequence[str]) -> list[str]:  # noqa: ARG001
    return [
        "intercept",
        "chaos_earlier_10min",
        "n_faults",
        "fault_turn_offset",
        *[f"pack:{p}" for p in others],
    ]


def features(r: VariantRadicals, others: Sequence[str]) -> list[float]:
    return [
        1.0,
        (REFERENCE_CHAOS_SEC - r.chaos_trigger_at_sec) / 600.0,
        float(r.n_faults),
        float(r.fault_turn_offset),
        *[1.0 if r.domain_pack == p else 0.0 for p in others],
    ]


# ---------------------------------------------------------------------------
# Fitting
# ---------------------------------------------------------------------------


def fit_difficulty(
    template_id: str,
    radicals: Sequence[VariantRadicals],
    measures: Mapping[str, tuple[float, float]],
) -> DifficultyModel:
    """LLTM over the calibrated scenarios of one template. ``measures``: id → (δ, SE)."""
    reference, others = _packs(radicals)
    used = [r for r in radicals if r.scenario_id in measures and measures[r.scenario_id][1] > 0]
    # Drop features with no variation among calibrated variants (not identified).
    names = feature_names(reference, others)
    xs_full = [features(r, others) for r in used]
    keep = [0] + [j for j in range(1, len(names)) if len({row[j] for row in xs_full}) > 1]
    names = [names[j] for j in keep]
    base = DifficultyModel(
        template_id=template_id,
        status="insufficient_data",
        n_variants=len(used),
        reference_pack=reference,
    )
    if len(used) < len(names) + MIN_EXTRA_VARIANTS:
        base.reason = (
            f"{len(used)} calibrated scenarios; the model needs at least "
            f"{len(names) + MIN_EXTRA_VARIANTS}"
        )
        return base
    x = [[row[j] for j in keep] for row in xs_full]
    y = [measures[r.scenario_id][0] for r in used]
    w = [1.0 / measures[r.scenario_id][1] ** 2 for r in used]
    fit = wls(x, y, w)
    if fit is None:
        base.reason = "the design is singular (radicals are confounded)"
        return base
    beta, cov, q = fit
    df = len(used) - len(names)
    # Conservative SEs: inflate by residual over-dispersion when Q exceeds its df.
    scale = max(1.0, q / df) if df > 0 else 1.0
    cov = [[c * scale for c in row] for row in cov]
    coefs = []
    for i, name in enumerate(names):
        se = math.sqrt(max(cov[i][i], 0.0))
        coefs.append(
            Coefficient(
                name=name,
                estimate=beta[i],
                se=se,
                ci_low=beta[i] - _Z95 * se,
                ci_high=beta[i] + _Z95 * se,
            )
        )
    flagged = [
        c.name.removeprefix("pack:")
        for c in coefs
        if c.name.startswith("pack:")
        and abs(c.estimate) > SURFACE_EFFECT_FLAG
        and (c.ci_low > 0 or c.ci_high < 0)
    ]
    return DifficultyModel(
        template_id=template_id,
        status="fitted",
        n_variants=len(used),
        reference_pack=reference,
        coefficients=coefs,
        covariance=cov,
        q_statistic=q,
        df=df,
        flagged_packs=flagged,
    )


def predict(model: DifficultyModel, r: VariantRadicals) -> tuple[float, float] | None:
    """Predicted δ and its SE for a (possibly untaken) variant; None if not fitted or the
    variant uses a pack the model has not seen."""
    if model.status != "fitted":
        return None
    names = [c.name for c in model.coefficients]
    packs = {n.removeprefix("pack:") for n in names if n.startswith("pack:")}
    if r.domain_pack != model.reference_pack and r.domain_pack not in packs:
        return None
    full = dict(
        zip(
            feature_names(model.reference_pack, sorted(packs)),
            features(r, sorted(packs)),
            strict=True,
        )
    )
    x = [full[n] for n in names]
    beta = [c.estimate for c in model.coefficients]
    mean = sum(b * v for b, v in zip(beta, x, strict=True))
    var = sum(x[i] * model.covariance[i][j] * x[j] for i in range(len(x)) for j in range(len(x)))
    return mean, math.sqrt(max(var, 0.0))


def compare_forms(
    radicals: Sequence[VariantRadicals],
    measures: Mapping[str, tuple[float, float]],
    margin: float = EQUIVALENCE_MARGIN,
) -> tuple[str | None, list[FormComparison]]:
    parent = next((r for r in radicals if r.is_parent), None)
    p = measures.get(parent.scenario_id) if parent else None
    out = []
    for r in radicals:
        if r.is_parent:
            continue
        m = measures.get(r.scenario_id)
        if m is None or p is None:
            out.append(
                FormComparison(
                    scenario_id=r.scenario_id,
                    domain_pack=r.domain_pack,
                    delta=m[0] if m else None,
                    se=m[1] if m else None,
                    status="not_calibrated",
                )
            )
            continue
        diff = m[0] - p[0]
        se = math.sqrt(m[1] ** 2 + p[1] ** 2)
        if abs(diff) + _Z90 * se < margin:
            status: FormStatus = "parallel"
        elif abs(diff) - _Z95 * se > 0 and abs(diff) > margin:
            status = "different"
        else:
            status = "undetermined"
        out.append(
            FormComparison(
                scenario_id=r.scenario_id,
                domain_pack=r.domain_pack,
                delta=m[0],
                se=m[1],
                diff_from_parent=diff,
                se_diff=se,
                status=status,
            )
        )
    return (parent.scenario_id if parent else None), out


def forms_reports(
    radicals: Sequence[VariantRadicals], calibration: MfrmCalibration
) -> dict[str, FormsReport]:
    """One report per template, from the scenario facet of an MFRM calibration."""
    if calibration.status == "insufficient_data":
        measures: dict[str, tuple[float, float]] = {}
    else:
        measures = {e.element: (e.measure, e.se) for e in calibration.scenarios if e.se is not None}
    by_template: dict[str, list[VariantRadicals]] = {}
    for r in radicals:
        by_template.setdefault(r.template_id, []).append(r)
    out = {}
    for tid, rs in sorted(by_template.items()):
        parent_id, forms = compare_forms(rs, measures)
        out[tid] = FormsReport(
            template_id=tid,
            parent_scenario_id=parent_id,
            forms=forms,
            model=fit_difficulty(tid, rs, measures),
        )
    return out
