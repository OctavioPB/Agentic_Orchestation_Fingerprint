"""Simulated cohorts with known parameters, for MFRM and LPA recovery tests."""

from __future__ import annotations

import random
from typing import Any

from services.evaluator.mfrm import DIMENSIONS, Observation, category_probs

TRUE_DELTA = {"scenario_a": -0.5, "scenario_b": 0.5}
TRUE_BETA = dict(zip(DIMENSIONS, [-0.6, -0.2, 0.0, 0.1, 0.3, 0.4], strict=True))
TRUE_RHO = {"shadow-m1|bars-1": -0.4, "shadow-m2|bars-1": 0.4}
TRUE_TAU = [-1.2, 0.0, 1.2]
TRUE_SIGMA = 1.2


def _draw(eta: float, rng: random.Random) -> int:
    u, acc = rng.random(), 0.0
    probs = category_probs(eta, TRUE_TAU)
    for k, p in enumerate(probs):
        acc += p
        if u <= acc:
            return k
    return len(probs) - 1


def mfrm_cohort(
    n: int = 400, linkers: int = 60, seed: int = 7, scenarios: tuple[str, ...] = ("a", "b")
) -> tuple[list[Observation], dict[str, float]]:
    """Half the candidates take scenario_a, half scenario_b; the first *linkers* take both."""
    rng = random.Random(seed)
    obs: list[Observation] = []
    truth: dict[str, float] = {}
    for i in range(n):
        person = f"p{i:04d}"
        theta = rng.gauss(0, TRUE_SIGMA)
        truth[person] = theta
        taken = [f"scenario_{scenarios[i % len(scenarios)]}"]
        if i < linkers:
            taken = [f"scenario_{s}" for s in scenarios]
        for scen in taken:
            for item in DIMENSIONS:
                if item == "decomposition_score":
                    rater = "shadow-m1|bars-1" if i % 3 else "shadow-m2|bars-1"
                else:
                    rater = "rules|3.0.0"
                eta = theta - TRUE_DELTA[scen] - TRUE_BETA[item] - TRUE_RHO.get(rater, 0.0)
                obs.append(
                    Observation(
                        person=person,
                        scenario=scen,
                        item=item,
                        rater=rater,
                        category=_draw(eta, rng),
                    )
                )
    return obs, truth


PROFILE_MEANS = [
    [0.8, 0.7, 0.6, 0.5, 0.4, 0.8],
    [0.3, 0.4, 0.7, 0.6, 0.7, 0.3],
    [0.5, 0.2, 0.3, 0.8, 0.5, 0.5],
]
PROFILE_WEIGHTS = [0.5, 0.3, 0.2]


def profile_cohort(
    n: int = 300, seed: int = 3, sd: float = 0.07
) -> tuple[dict[str, dict[str, float | None]], dict[str, int]]:
    rng = random.Random(seed)
    vectors: dict[str, dict[str, float | None]] = {}
    labels: dict[str, int] = {}
    for i in range(n):
        j = rng.choices(range(3), PROFILE_WEIGHTS)[0]
        person = f"p{i:04d}"
        labels[person] = j
        vectors[person] = {
            d: min(1.0, max(0.0, rng.gauss(PROFILE_MEANS[j][k], sd)))
            for k, d in enumerate(DIMENSIONS)
        }
    return vectors, labels


def fingerprint(
    scores: dict[str, float | None],
    *,
    shadow_model: str = "shadow-m1",
    scenario_id: str = "scenario_a",
    insufficient: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "scenario_id": scenario_id,
        "scores": scores,
        "score_details": {d: {"status": "insufficient_evidence"} for d in insufficient},
        "provenance": {
            "scoring_version": "3.0.0",
            "shadow_model_id": shadow_model,
            "shadow_rubric_version": "bars-1",
        },
    }
