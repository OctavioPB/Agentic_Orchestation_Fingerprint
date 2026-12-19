"""Inter-rater reliability statistics (Sprint 13, RESEARCH.md §4.2, ADR-007).

Krippendorff's alpha is the agreement coefficient used throughout orchid's judge-reliability
protocol: between repeated Shadow Agent samples, between human SMEs, and between the
Shadow Agent and the SME consensus. It corrects for chance agreement, handles any number
of raters, tolerates missing ratings, and supports ordinal data (our 0-10 rubric scales).

Stdlib only. Implementation follows Krippendorff (2011), "Computing Krippendorff's
Alpha-Reliability", via the coincidence matrix.

Interpretation thresholds (Krippendorff 2004): alpha >= 0.800 supports decisions;
0.667 <= alpha < 0.800 supports only tentative, exploratory conclusions.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Hashable, Sequence
from itertools import permutations
from typing import Literal

Level = Literal["nominal", "ordinal", "interval", "ratio"]

ALPHA_DECISION = 0.800
ALPHA_EXPLORATORY = 0.667


def krippendorff_alpha(
    units: Sequence[Sequence[float | None]],
    level: Level = "ordinal",
) -> float | None:
    """Krippendorff's alpha over ``units``: one list of ratings per unit (one per rater).

    ``None`` marks a missing rating. Units with fewer than two ratings carry no pairable
    information and are ignored. Returns ``None`` when alpha is undefined: fewer than two
    pairable values, or no disagreement is even possible (every value identical), in which
    case expected disagreement is zero.
    """
    pairable = [[v for v in u if v is not None] for u in units]
    pairable = [u for u in pairable if len(u) >= 2]
    if not pairable:
        return None

    coincidence: Counter[tuple[float, float]] = Counter()
    for u in pairable:
        weight = 1.0 / (len(u) - 1)
        for a, b in permutations(u, 2):
            coincidence[(a, b)] += weight

    marginals: Counter[float] = Counter()
    for (c, _k), o in coincidence.items():
        marginals[c] += o
    n = sum(marginals.values())
    if n < 2:
        return None

    values = sorted(marginals)
    delta = _delta_fn(level, values, marginals)

    observed = sum(o * delta(c, k) for (c, k), o in coincidence.items())
    expected = sum(marginals[c] * marginals[k] * delta(c, k) for c in values for k in values) / (
        n - 1
    )
    if expected == 0:
        return None
    return 1.0 - observed / expected


def _delta_fn(level: Level, values: list[float], marginals: Counter[float]):  # type: ignore[no-untyped-def]
    if level == "nominal":
        return lambda c, k: 0.0 if c == k else 1.0
    if level == "interval":
        return lambda c, k: (c - k) ** 2
    if level == "ratio":
        return lambda c, k: 0.0 if c + k == 0 else ((c - k) / (c + k)) ** 2
    if level == "ordinal":
        index = {v: i for i, v in enumerate(values)}
        cumulative = [0.0]
        for v in values:
            cumulative.append(cumulative[-1] + marginals[v])

        def ordinal(c: float, k: float) -> float:
            i, j = sorted((index[c], index[k]))
            between = cumulative[j + 1] - cumulative[i]  # sum of n_g for g in [c, k]
            return (between - (marginals[c] + marginals[k]) / 2.0) ** 2

        return ordinal
    raise ValueError(f"unknown measurement level: {level}")


def reliability_band(alpha: float | None) -> Literal["high", "adequate", "low", "unknown"]:
    """Map alpha onto Krippendorff's usage bands."""
    if alpha is None:
        return "unknown"
    if alpha >= ALPHA_DECISION:
        return "high"
    if alpha >= ALPHA_EXPLORATORY:
        return "adequate"
    return "low"


def units_from_ratings(
    ratings: dict[Hashable, dict[Hashable, float | None]],
) -> list[list[float | None]]:
    """Convert ``{unit: {rater: value}}`` into the per-unit lists alpha expects.

    Raters are aligned across units so missing ratings are explicit ``None``.
    """
    raters = sorted({r for by_rater in ratings.values() for r in by_rater}, key=str)
    return [[by_rater.get(r) for r in raters] for by_rater in ratings.values()]
