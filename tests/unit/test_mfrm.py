"""Many-facet Rasch measurement (services/evaluator/mfrm.py) — parameter recovery on
simulated cohorts with known truth, design checks and scoring against a calibration."""

from __future__ import annotations

import math

import pytest
from tests.unit.psychometric_sim import TRUE_BETA, TRUE_SIGMA, fingerprint, mfrm_cohort

from services.evaluator.mfrm import (
    MIN_LINKING_PERSONS,
    MfrmCalibration,
    Observation,
    calibrate,
    categorize,
    category_probs,
    linking,
    measure_observations,
    observations_from_fingerprint,
    person_measures,
)


@pytest.fixture(scope="module")
def cohort() -> tuple[list[Observation], dict[str, float], MfrmCalibration]:
    obs, truth = mfrm_cohort()
    return obs, truth, calibrate(obs, tenant_id="t")


def _m(elements, name: str) -> float:  # noqa: ANN001
    return next(e.measure for e in elements if e.element == name)


def _corr(a: list[float], b: list[float]) -> float:
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b, strict=True))
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    return cov / math.sqrt(va * vb)


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("score", "cat"), [(0.0, 0), (0.2499, 0), (0.25, 1), (0.5, 2), (0.749, 2), (0.75, 3), (1, 3)]
)
def test_categorize(score: float, cat: int) -> None:
    assert categorize(score) == cat


def test_category_probs_are_a_distribution_increasing_in_eta() -> None:
    tau = [-1.0, 0.0, 1.0]
    means = []
    for eta in (-3, -1, 0, 1, 3):
        p = category_probs(eta, tau)
        assert sum(p) == pytest.approx(1.0)
        means.append(sum(k * v for k, v in enumerate(p)))
    assert means == sorted(means)
    assert category_probs(0.0, tau) == pytest.approx(list(reversed(category_probs(0.0, tau))))


def test_observations_skip_missing_and_insufficient_and_name_raters() -> None:
    fp = fingerprint(
        {
            "efficiency_ratio": None,
            "trust_calibration": 0.8,
            "decomposition_score": 0.3,
            "verification": 0.9,
        },
        insufficient=("verification",),
    )
    obs = {o.item: o for o in observations_from_fingerprint("c1", "scenario_a", fp)}
    assert set(obs) == {"trust_calibration", "decomposition_score"}
    assert obs["decomposition_score"].rater == "shadow-m1|bars-1"
    assert obs["trust_calibration"].rater == "rules|3.0.0"
    assert obs["trust_calibration"].category == 3 and obs["decomposition_score"].category == 1


def _obs(person: str, scenario: str) -> Observation:
    return Observation(
        person=person, scenario=scenario, item="verification", rater="rules|3.0.0", category=1
    )


def test_linking_designs() -> None:
    assert linking([_obs("p", "a")])[0] == "single_scenario"
    disconnected = [_obs("p1", "a"), _obs("p2", "b")]
    assert linking(disconnected)[0] == "equivalent_groups"
    assert linking(disconnected)[2] == [["a"], ["b"]]
    few = [
        o for i in range(MIN_LINKING_PERSONS - 1) for o in (_obs(f"p{i}", "a"), _obs(f"p{i}", "b"))
    ]
    assert linking(few)[0] == "equivalent_groups"  # connected, but too few linking persons
    many = few + [_obs("pz", "a"), _obs("pz", "b")]
    design, linkers, comps = linking(many)
    assert (design, linkers, comps) == ("common_persons", MIN_LINKING_PERSONS, [["a", "b"]])


def test_too_few_candidates_is_not_fitted() -> None:
    obs, _ = mfrm_cohort(n=40, linkers=0)
    cal = calibrate(obs)
    assert cal.status == "insufficient_data" and cal.sigma is None and not cal.items
    m = measure_observations(obs[:6], cal)
    assert m.status == "not_calibrated" and m.theta is None


def test_one_category_is_not_fitted() -> None:
    obs = [
        Observation(person=f"p{i}", scenario="a", item="verification", rater="r", category=2)
        for i in range(60)
    ]
    assert calibrate(obs).status == "insufficient_data"


# ---------------------------------------------------------------------------
# Recovery of known parameters
# ---------------------------------------------------------------------------


def test_recovers_scenario_difficulty_on_one_scale(cohort) -> None:  # noqa: ANN001
    _, _, cal = cohort
    assert cal.converged and cal.status == "calibrated"
    assert cal.linking_design == "common_persons" and cal.linking_persons == 60
    gap = _m(cal.scenarios, "scenario_b") - _m(cal.scenarios, "scenario_a")
    assert gap == pytest.approx(1.0, abs=0.25)  # true gap: 1.0 logit


def test_recovers_rater_severity_drift(cohort) -> None:  # noqa: ANN001
    _, _, cal = cohort
    m1 = _m(cal.raters, "decomposition_score@shadow-m1|bars-1")
    m2 = _m(cal.raters, "decomposition_score@shadow-m2|bars-1")
    assert m2 - m1 == pytest.approx(0.8, abs=0.3)  # true: m2 is 0.8 logit more severe
    assert m1 + m2 == pytest.approx(0.0, abs=1e-6)  # centred within the dimension


def test_recovers_dimension_order_and_population(cohort) -> None:  # noqa: ANN001
    _, _, cal = cohort
    est = [_m(cal.items, d) for d in TRUE_BETA]
    assert _corr(est, list(TRUE_BETA.values())) > 0.95
    assert sum(e.measure for e in cal.items) == pytest.approx(0.0, abs=1e-3)
    assert sum(cal.thresholds) == pytest.approx(0.0, abs=1e-3)
    assert cal.thresholds == sorted(cal.thresholds)
    assert cal.sigma == pytest.approx(TRUE_SIGMA, abs=0.25)
    assert cal.person_reliability is not None and cal.person_reliability > 0.6


def test_person_measures_track_true_ability(cohort) -> None:  # noqa: ANN001
    obs, truth, cal = cohort
    pm = person_measures(obs, cal)
    assert len(pm) == len(truth)
    assert _corr([m.theta for m in pm], [truth[m.person] for m in pm]) > 0.8
    assert all(m.psd > 0 for m in pm)


def test_simulated_data_fits(cohort) -> None:  # noqa: ANN001
    _, _, cal = cohort
    assert not any(e.misfit for e in cal.scenarios + cal.items + cal.raters)


def test_exploratory_when_a_scenario_is_small() -> None:
    obs, _ = mfrm_cohort(n=200, linkers=40)
    cal = calibrate(obs)
    assert cal.status == "exploratory" and "exploratory" in (cal.reason or "")


def test_report_holds_no_candidate_ids(cohort) -> None:  # noqa: ANN001
    _, _, cal = cohort
    assert "p0001" not in cal.model_dump_json()


# ---------------------------------------------------------------------------
# Measuring a new session against the calibration
# ---------------------------------------------------------------------------


def _session(scenario: str, cat: int, rater: str = "shadow-m1|bars-1") -> list[Observation]:
    return [
        Observation(
            person="new",
            scenario=scenario,
            item=item,
            rater=rater if item == "decomposition_score" else "rules|3.0.0",
            category=cat,
        )
        for item in TRUE_BETA
    ]


def test_same_raw_performance_on_a_harder_scenario_measures_higher(cohort) -> None:  # noqa: ANN001
    _, _, cal = cohort
    easy = measure_observations(_session("scenario_a", 2), cal)
    hard = measure_observations(_session("scenario_b", 2), cal)
    assert easy.status == hard.status == "measured"
    assert hard.theta > easy.theta + 0.5
    assert 0 < easy.percentile < hard.percentile < 1


def test_measure_is_monotone_in_performance(cohort) -> None:  # noqa: ANN001
    _, _, cal = cohort
    thetas = [measure_observations(_session("scenario_a", c), cal).theta for c in range(4)]
    assert thetas == sorted(thetas) and len(set(thetas)) == 4


def test_severe_rater_is_corrected(cohort) -> None:  # noqa: ANN001
    _, _, cal = cohort
    lenient = measure_observations(_session("scenario_a", 2, "shadow-m1|bars-1"), cal)
    severe = measure_observations(_session("scenario_a", 2, "shadow-m2|bars-1"), cal)
    assert severe.theta > lenient.theta  # same categories from a harsher judge → abler


def test_uncalibrated_facets(cohort) -> None:  # noqa: ANN001
    _, _, cal = cohort
    new_rater = measure_observations(_session("scenario_a", 2, "shadow-m9|bars-1"), cal)
    assert new_rater.status == "measured"
    assert new_rater.uncalibrated_facets == ["rater:decomposition_score@shadow-m9|bars-1"]
    unknown = measure_observations(_session("scenario_z", 2), cal)
    assert unknown.status == "insufficient_evidence" and unknown.theta is None
    assert "scenario:scenario_z" in unknown.uncalibrated_facets
