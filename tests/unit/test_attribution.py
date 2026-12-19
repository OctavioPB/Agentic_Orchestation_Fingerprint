"""Exact Shapley attribution of a session's MFRM measure (Sprint 19, ADR-015)."""

from __future__ import annotations

import itertools
import math

import pytest

from services.evaluator.mfrm import (
    ATTRIBUTION_VERSION,
    FacetElement,
    MfrmCalibration,
    Observation,
    _eap,
    measure_observations,
    shapley_contributions,
)

_ITEMS = {
    "trust_calibration": -0.4,
    "verification": 0.3,
    "chaos_resilience": 0.8,
    "correction_velocity": 0.0,
    "decomposition_score": 0.0,
}


def _calibration() -> MfrmCalibration:
    return MfrmCalibration(
        status="calibrated",
        n_persons=300,
        n_obs=1500,
        category_map={0: 0, 1: 1, 2: 2, 3: 3},
        thresholds=[-1.2, 0.0, 1.2],
        sigma=1.3,
        scenarios=[FacetElement(element="s1", measure=0.1, se=0.05, n_obs=1500)],
        items=[FacetElement(element=k, measure=v, se=0.05, n_obs=300) for k, v in _ITEMS.items()],
    )


def _obs(**cats: int) -> list[Observation]:
    return [
        Observation(person="p", scenario="s1", item=k, rater="rules|3.0.0", category=c)
        for k, c in cats.items()
    ]


def _brute_force(players: list[tuple[str, float, int]], cal: MfrmCalibration) -> list[float]:
    """The textbook definition: average marginal contribution over all orderings."""
    n = len(players)
    totals = [0.0] * n
    perms = list(itertools.permutations(range(n)))
    for order in perms:
        seen: list[int] = []
        for i in order:
            before = _eap([(players[j][1], players[j][2]) for j in seen], cal)[0]
            seen.append(i)
            after = _eap([(players[j][1], players[j][2]) for j in seen], cal)[0]
            totals[i] += after - before
    return [t / len(perms) for t in totals]


def test_contributions_add_up_to_theta() -> None:
    m = measure_observations(
        _obs(trust_calibration=3, verification=1, chaos_resilience=2, correction_velocity=0),
        _calibration(),
    )
    assert m.status == "measured" and m.attribution_version == ATTRIBUTION_VERSION
    assert [c.dimension for c in m.contributions] == [
        "trust_calibration",
        "verification",
        "chaos_resilience",
        "correction_velocity",
    ]
    assert math.isclose(sum(c.logits for c in m.contributions), m.theta, abs_tol=1e-3)


def test_matches_the_permutation_definition() -> None:
    cal = _calibration()
    players = [
        ("trust_calibration", 0.1 - 0.4, 3),
        ("verification", 0.4, 0),
        ("chaos_resilience", 0.9, 2),
        ("correction_velocity", 0.1, 1),
    ]
    exact = [c.logits for c in shapley_contributions(players, cal)]
    assert exact == pytest.approx(_brute_force(players, cal), abs=1e-4)


def test_identical_information_gets_identical_credit() -> None:
    m = measure_observations(
        _obs(correction_velocity=2, decomposition_score=2, trust_calibration=0), _calibration()
    )
    by = {c.dimension: c.logits for c in m.contributions}
    assert by["correction_velocity"] == pytest.approx(by["decomposition_score"], abs=1e-9)


def test_a_higher_category_never_lowers_its_own_contribution() -> None:
    cal = _calibration()
    previous = -math.inf
    for cat in range(4):
        m = measure_observations(_obs(verification=cat, trust_calibration=2), cal)
        mine = next(c.logits for c in m.contributions if c.dimension == "verification")
        assert mine > previous
        previous = mine


def test_signs_follow_the_evidence() -> None:
    m = measure_observations(_obs(trust_calibration=3, chaos_resilience=0), _calibration())
    by = {c.dimension: c.logits for c in m.contributions}
    assert by["trust_calibration"] > 0 > by["chaos_resilience"]


def test_a_single_dimension_explains_all_of_theta() -> None:
    m = measure_observations(_obs(verification=3), _calibration())
    (only,) = m.contributions
    assert only.logits == pytest.approx(m.theta, abs=1e-4)


def test_unmeasured_sessions_have_no_attribution() -> None:
    cal = _calibration()
    cal_missing = cal.model_copy(update={"sigma": None, "status": "insufficient_data"})
    assert measure_observations(_obs(verification=3), cal_missing).contributions == []
    nothing = measure_observations(
        [Observation(person="p", scenario="unknown", item="verification", rater="r", category=2)],
        cal,
    )
    assert nothing.status == "insufficient_evidence" and nothing.contributions == []


def test_too_many_players_is_refused() -> None:
    with pytest.raises(ValueError):
        shapley_contributions([(f"d{i}", 0.0, 1) for i in range(13)], _calibration())


def test_reports_the_observed_band_when_categories_were_collapsed() -> None:
    # Calibration never saw category 1: observed 0 and 1 both map to model category 0.
    cal = _calibration().model_copy(
        update={"category_map": {0: 0, 2: 1, 3: 2}, "thresholds": [-0.5, 0.8]}
    )
    m = measure_observations(_obs(verification=1, trust_calibration=3), cal)
    by = {c.dimension: c.category for c in m.contributions}
    assert by == {"verification": 1, "trust_calibration": 3}


def test_bulk_measurement_skips_attribution_but_keeps_theta() -> None:
    from services.evaluator.mfrm import person_measures

    cal = _calibration()
    obs = _obs(trust_calibration=3, verification=1)
    (pm,) = person_measures(obs, cal)
    full = measure_observations(obs, cal)
    assert pm.theta == full.theta and full.contributions
    assert measure_observations(obs, cal, attribute=False).contributions == []
