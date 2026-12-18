"""Judge reliability protocol (Sprint 13, ADR-007): alpha, k-sample aggregation, intervals."""
from __future__ import annotations

import random

import pytest

from services.evaluator.reliability import (
    krippendorff_alpha,
    reliability_band,
    units_from_ratings,
)
from services.evaluator.scoring import decomposition_score
from services.evaluator.shadow_agent import (
    PromptScore,
    ShadowAgentResult,
    aggregate_samples,
)

N = None

# Krippendorff (2011), "Computing Krippendorff's Alpha-Reliability": 4 coders x 12 units
# with missing data. Published values: nominal .743, ordinal .815, interval .849, ratio .797.
_K2011 = [
    list(u)
    for u in zip(
        [1, 2, 3, 3, 2, 1, 4, 1, 2, N, N, N],
        [1, 2, 3, 3, 2, 2, 4, 1, 2, 5, N, 3],
        [N, 3, 3, 3, 2, 3, 4, 2, 2, 5, 1, N],
        [1, 2, 3, 3, 2, 4, 4, 1, 2, 5, 1, N],
        strict=True,
    )
]


class TestKrippendorffAlpha:
    @pytest.mark.parametrize(
        ("level", "expected"),
        [("nominal", 0.743), ("ordinal", 0.815), ("interval", 0.849), ("ratio", 0.797)],
    )
    def test_reproduces_published_reference_values(self, level: str, expected: float) -> None:
        assert krippendorff_alpha(_K2011, level) == pytest.approx(expected, abs=5e-4)  # type: ignore[arg-type]

    def test_perfect_agreement_is_one(self) -> None:
        assert krippendorff_alpha([[1, 1], [5, 5], [9, 9]]) == pytest.approx(1.0)

    def test_systematic_disagreement_is_negative(self) -> None:
        assert krippendorff_alpha([[1, 9], [9, 1], [1, 9], [9, 1]], "interval") < 0  # type: ignore[operator]

    def test_undefined_without_variation_or_pairs(self) -> None:
        assert krippendorff_alpha([[5, 5], [5, 5]]) is None  # no disagreement possible
        assert krippendorff_alpha([[1], [2, N]]) is None  # nothing pairable
        assert krippendorff_alpha([]) is None

    def test_rater_order_does_not_matter(self) -> None:
        swapped = [list(reversed(u)) for u in _K2011]
        assert krippendorff_alpha(swapped) == pytest.approx(krippendorff_alpha(_K2011))  # type: ignore[arg-type]

    def test_ordinal_ignores_spacing_interval_does_not(self) -> None:
        # Monotone relabelling preserves ordinal alpha but changes interval alpha.
        relabel = {1: 1, 2: 2, 3: 3, 4: 4, 5: 50}
        stretched = [[N if v is None else relabel[v] for v in u] for u in _K2011]
        assert krippendorff_alpha(stretched, "ordinal") == pytest.approx(
            krippendorff_alpha(_K2011, "ordinal")  # type: ignore[arg-type]
        )
        assert krippendorff_alpha(stretched, "interval") != pytest.approx(
            krippendorff_alpha(_K2011, "interval")  # type: ignore[arg-type]
        )

    def test_noise_lowers_alpha(self) -> None:
        rng = random.Random(7)
        truth = [rng.randint(0, 10) for _ in range(40)]
        clean = [[t, t] for t in truth]
        noisy = [[t, min(10, max(0, t + rng.choice([-3, 3])))] for t in truth]
        assert krippendorff_alpha(noisy) < krippendorff_alpha(clean)  # type: ignore[operator]

    def test_units_from_ratings_aligns_missing(self) -> None:
        units = units_from_ratings({"u1": {"a": 1, "b": 2}, "u2": {"b": 3}})
        assert units == [[1, 2], [None, 3]]

    @pytest.mark.parametrize(
        ("alpha", "band"),
        [(None, "unknown"), (0.5, "low"), (0.667, "adequate"), (0.79, "adequate"), (0.8, "high")],
    )
    def test_bands(self, alpha: float | None, band: str) -> None:
        assert reliability_band(alpha) == band


def _sample(scores: dict[str, tuple[int, int, int]], style: str | None = "debugger"):
    return ShadowAgentResult(
        prompt_scores=[
            PromptScore(event_id=k, clarity=c, specificity=s, context_richness=r)
            for k, (c, s, r) in scores.items()
        ],
        reasoning_trace=[f"trace-{style}"],
        style_cluster=style,  # type: ignore[arg-type]
        style_narrative=f"narrative-{style}",
    )


class TestAggregateSamples:
    def _agg(self, samples, ids=("p1", "p2")):  # type: ignore[no-untyped-def]
        return aggregate_samples(
            samples, prompt_ids=list(ids), model_id="m", samples_requested=len(samples)
        )

    def test_median_per_sub_dimension(self) -> None:
        r = self._agg(
            [
                _sample({"p1": (2, 5, 8)}),
                _sample({"p1": (4, 5, 9)}),
                _sample({"p1": (9, 6, 1)}),
            ],
            ids=("p1",),
        )
        (ps,) = r.prompt_scores
        assert (ps.clarity, ps.specificity, ps.context_richness) == (4, 5, 8)
        assert ps.n_samples == 3
        assert ps.spread == 8  # context_richness ranges 1..9
        assert len(ps.sample_means) == 3

    def test_one_outlier_sample_does_not_move_the_median(self) -> None:
        base = [_sample({"p1": (7, 7, 7), "p2": (3, 3, 3)}) for _ in range(4)]
        outlier = _sample({"p1": (0, 0, 0), "p2": (10, 10, 10)})
        r = self._agg([*base, outlier])
        assert [ps.mean_score for ps in r.prompt_scores] == [7, 3]

    def test_prompt_missing_from_every_sample_is_not_imputed(self) -> None:
        r = self._agg([_sample({"p1": (5, 5, 5)}), _sample({"p1": (6, 6, 6)})])
        assert [ps.event_id for ps in r.prompt_scores] == ["p1"]

    def test_partial_coverage_uses_available_samples(self) -> None:
        r = self._agg([_sample({"p1": (5, 5, 5), "p2": (2, 2, 2)}), _sample({"p1": (6, 6, 6)})])
        assert r.prompt_scores[1].n_samples == 1

    def test_style_majority_vote_and_agreement(self) -> None:
        r = self._agg(
            [
                _sample({"p1": (5, 5, 5)}, "executor"),
                _sample({"p1": (5, 5, 5)}, "debugger"),
                _sample({"p1": (5, 5, 5)}, "debugger"),
            ]
        )
        assert r.style_cluster == "debugger"
        assert r.style_narrative == "narrative-debugger"
        assert r.judge_reliability is not None
        assert r.judge_reliability.style_agreement == pytest.approx(2 / 3, abs=1e-4)

    def test_style_tie_goes_to_earliest_sample(self) -> None:
        r = self._agg([_sample({}, "architect"), _sample({}, "delegator")])
        assert r.style_cluster == "architect"

    def test_consistent_judge_is_high_noisy_judge_is_low(self) -> None:
        rng = random.Random(3)
        ids = [f"p{i}" for i in range(12)]
        truth = {i: rng.randint(1, 9) for i in ids}

        def judge(noise: int) -> ShadowAgentResult:
            def v(t: int) -> int:
                return min(10, max(0, t + rng.randint(-noise, noise)))

            return _sample({i: (v(t), v(t), v(t)) for i, t in truth.items()})

        steady = self._agg([judge(0) for _ in range(5)], ids=ids).judge_reliability
        shaky = self._agg([judge(6) for _ in range(5)], ids=ids).judge_reliability
        assert steady is not None and shaky is not None
        assert steady.band == "high"
        assert shaky.alpha_ordinal is not None and shaky.alpha_ordinal < 0.667
        assert shaky.mean_spread > steady.mean_spread  # type: ignore[operator]

    def test_single_sample_has_no_alpha(self) -> None:
        r = self._agg([_sample({"p1": (5, 5, 5), "p2": (1, 1, 1)})])
        assert r.judge_reliability is not None
        assert r.judge_reliability.alpha_ordinal is None
        assert r.judge_reliability.band == "unknown"


class TestDecompositionWithJudgeNoise:
    def _scores(self, means: list[list[float]]) -> list[PromptScore]:
        out = []
        for i, sample_means in enumerate(means):
            m = sorted(sample_means)[len(sample_means) // 2]
            out.append(
                PromptScore(
                    event_id=f"p{i}",
                    clarity=m,
                    specificity=m,
                    context_richness=m,
                    sample_means=sample_means,
                )
            )
        return out

    def test_noisier_judge_widens_interval(self) -> None:
        steady = self._scores([[6, 6, 6, 6, 6], [4, 4, 4, 4, 4], [7, 7, 7, 7, 7]])
        noisy = self._scores([[1, 6, 6, 10, 2], [0, 4, 9, 4, 8], [7, 1, 10, 7, 3]])
        a = decomposition_score(steady, seed="s")
        b = decomposition_score(noisy, seed="s")
        assert a.value == b.value
        assert (b.ci_high - b.ci_low) > (a.ci_high - a.ci_low)  # type: ignore[operator]

    def test_interval_contains_point_estimate_and_is_reproducible(self) -> None:
        scores = self._scores([[5, 6, 7], [2, 3, 4], [8, 8, 9]])
        a = decomposition_score(scores, seed="sess")
        assert a.ci_low <= a.value <= a.ci_high  # type: ignore[operator]
        assert decomposition_score(scores, seed="sess") == a

    def test_dict_scores_without_samples_still_work(self) -> None:
        r = decomposition_score(
            [{"clarity": 6, "specificity": 6, "context_richness": 6}], seed="x"
        )
        assert r.value == pytest.approx(0.6)
        assert r.method == "median_of_k_shadow_prompt_quality"
