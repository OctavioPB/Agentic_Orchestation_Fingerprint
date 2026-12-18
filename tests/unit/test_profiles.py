"""Latent profile analysis (services/evaluator/profiles.py) — recovery of known profiles."""

from __future__ import annotations

import random

import pytest
from tests.unit.psychometric_sim import PROFILE_MEANS, profile_cohort

from services.evaluator.mfrm import DIMENSIONS
from services.evaluator.profiles import ProfileModel, fit_profiles, membership

_FAST = {"max_profiles": 4, "restarts": 3}


@pytest.fixture(scope="module")
def fitted() -> tuple[dict, dict, ProfileModel]:
    vectors, labels = profile_cohort()
    return vectors, labels, fit_profiles(vectors, tenant_id="t", scenario_id="s", **_FAST)


def test_bic_recovers_the_number_of_profiles(fitted) -> None:  # noqa: ANN001
    _, _, model = fitted
    assert model.status == "calibrated" and model.k == 3
    bics = {c.k: c.bic for c in model.choices}
    assert bics[3] == min(bics.values())
    assert model.entropy is not None and model.entropy > 0.9


def test_profile_means_and_shares_are_recovered(fitted) -> None:  # noqa: ANN001
    _, _, model = fitted
    assert [p.profile_id for p in model.profiles] == [1, 2, 3]
    assert [p.share for p in model.profiles] == sorted((p.share for p in model.profiles),
                                                       reverse=True)
    for p in model.profiles:
        est = [p.means[d] for d in DIMENSIONS]
        best = min(PROFILE_MEANS, key=lambda t, e=est: sum((a - b) ** 2
                                                          for a, b in zip(t, e, strict=True)))
        assert all(abs(a - b) < 0.05 for a, b in zip(est, best, strict=True))


def test_labels_are_descriptive(fitted) -> None:  # noqa: ANN001
    _, _, model = fitted
    largest = model.profiles[0]  # true profile 0: high efficiency + verification
    assert "high efficiency_ratio" in largest.label and "high verification" in largest.label
    for word in ("hire", "strong", "weak", "good", "bad"):
        assert all(word not in p.label for p in model.profiles)


def test_membership_is_soft_and_matches_truth(fitted) -> None:  # noqa: ANN001
    vectors, labels, model = fitted
    agree = 0
    for person, vec in vectors.items():
        m = membership(vec, model)
        assert m.status == "assigned"
        assert sum(m.probabilities.values()) == pytest.approx(1.0, abs=1e-3)
        top_means = [model.profiles[m.top_profile - 1].means[d] for d in DIMENSIONS]
        truth = PROFILE_MEANS[labels[person]]
        agree += all(abs(a - b) < 0.1 for a, b in zip(top_means, truth, strict=True))
    assert agree / len(vectors) > 0.95


def test_membership_marginalises_missing_dimensions(fitted) -> None:  # noqa: ANN001
    _, _, model = fitted
    partial = membership({"efficiency_ratio": 0.8, "verification": 0.8}, model)
    assert partial.status == "assigned" and partial.n_dimensions == 2
    halfway = membership({"efficiency_ratio": 0.4}, model)  # between means 0.3 and 0.5
    assert max(halfway.probabilities.values()) < 0.99  # ambiguous evidence stays soft
    assert membership({}, model).status == "insufficient_evidence"


def test_one_homogeneous_group_gives_one_profile() -> None:
    rng = random.Random(1)
    vectors = {f"p{i}": {d: rng.gauss(0.5, 0.1) for d in DIMENSIONS} for i in range(120)}
    model = fit_profiles(vectors, **_FAST)
    assert model.k == 1 and model.status == "exploratory"
    assert model.profiles[0].label == "near average on every dimension"


def test_tiny_profiles_are_inadmissible() -> None:
    vectors, _ = profile_cohort(n=200)
    model = fit_profiles(vectors, **_FAST)
    for c in model.choices:
        assert c.admissible == (c.min_share >= 0.05)
    assert next(c for c in model.choices if c.k == model.k).admissible


def test_sparse_dimensions_are_dropped_and_incomplete_rows_excluded() -> None:
    vectors, _ = profile_cohort(n=120)
    for i, v in enumerate(vectors.values()):
        v["efficiency_ratio"] = None  # never scored (no AI-solo baseline)
        if i < 10:
            v["verification"] = None
    model = fit_profiles(vectors, **_FAST)
    assert "efficiency_ratio" not in model.dimensions
    assert "verification" in model.dimensions  # 92 % coverage
    assert model.n_persons == 110 and model.n_excluded == 10


def test_too_few_candidates_is_not_fitted() -> None:
    vectors, _ = profile_cohort(n=30)
    model = fit_profiles(vectors)
    assert model.status == "insufficient_data" and not model.profiles
    assert membership(next(iter(vectors.values())), model).status == "not_calibrated"
