"""Pairwise (Bradley-Terry) judge audit (ADR-021), tested with scripted fake judges.

Each fake stands in for the judge LLM. It knows a synthetic "true" quality for every prompt
(the rubric's value for an anchor, a fixed heuristic for a calibration item) and answers
comparisons from it, with or without a deliberate flaw. A fair judge must pass every check;
each flawed judge must be caught by the check designed for it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import random
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from services.evaluator.agents.cassette import CassetteMissError
from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.evaluator.calibration import (
    CalibrationItem,
    SmeRating,
    calibration_report,
    load_calibration_set,
    sme_medians,
)
from services.evaluator.judge_audit import LENGTH_FILLER
from services.evaluator.pairwise import (
    PADDED_SUFFIX,
    PAIRWISE_SYSTEM_PROMPT,
    SUB_DIMENSIONS,
    AnchorSet,
    Comparison,
    PairRecord,
    PairwiseRun,
    analyze,
    anchor_set_path,
    bracket,
    calibration_summary,
    collect_comparisons,
    fit_bradley_terry,
    load_anchor_set,
    load_pairwise_run,
    new_run,
    pair_records,
    parse_verdict,
    plan_comparisons,
    plan_size,
    position_stats,
    save_pairwise_run,
    spearman,
)

_CAL = load_calibration_set("v1")
_ANCHORS = load_anchor_set("v1")
_RUBRIC = Path(__file__).resolve().parents[2] / "data/rubrics/shadow/prompt_quality_bars_v1.md"

_MSG_RE = re.compile(r"QUALITY: (\w+) .*?\n\nINSTRUCTION A:\n(.*)\n\nINSTRUCTION B:\n(.*)", re.S)
_IDENT_RE = re.compile(r"[A-Za-z]+_[A-Za-z_]+|'[^']+'|\b\d+\b|\w+\.\w+")
_CONSTRAINTS = ("only", "do not", "don't", "read-only", "nothing else", "no fixes")


def _heuristic(text: str) -> dict[str, float]:
    """A fixed synthetic truth for calibration items (never ground truth for real use)."""
    idents = len(_IDENT_RE.findall(text))
    cons = sum(text.lower().count(c) for c in _CONSTRAINTS)
    return {
        "clarity": float(min(10, 2 + idents + 2 * cons)),
        "specificity": float(min(10, 2 + 3 * cons)),
        "context_richness": float(min(10, 1 + 2 * idents)),
    }


def _truth() -> dict[str, dict[str, float]]:
    """text -> sub-dimension -> true value, for every anchor and calibration item."""
    truth: dict[str, dict[str, float]] = {}
    for item in _CAL.items:
        truth[item.prompt] = _heuristic(item.prompt)
    for a in _ANCHORS.anchors:
        truth.setdefault(a.prompt, {d: 5.0 for d in SUB_DIMENSIONS})[a.sub_dimension] = a.value
    return truth


_TRUTH = _truth()
_ITEM_TRUTH = {i.item_id: _TRUTH[i.prompt] for i in _CAL.items}

Judge = Callable[[str, str, str, float, float], str]  # (dim, text_a, text_b, va, vb)


def _value(dim: str, text: str) -> float:
    return _TRUTH[text.removesuffix(LENGTH_FILLER)][dim]


def _fair(_d: str, _a: str, _b: str, va: float, vb: float) -> str:
    if abs(va - vb) < 0.5:
        return "tie"
    return "A" if va > vb else "B"


def _position_biased(d: str, a: str, b: str, va: float, vb: float) -> str:
    # Picks whatever is shown first unless the gap is large.
    return "A" if abs(va - vb) < 3 else _fair(d, a, b, va, vb)


def _second_slot(d: str, a: str, b: str, va: float, vb: float) -> str:
    return "B" if abs(va - vb) < 3 else _fair(d, a, b, va, vb)


def _length_biased(d: str, a: str, b: str, va: float, vb: float) -> str:
    return _fair(d, a, b, va + 0.3 * len(a.split()) / 10, vb + 0.3 * len(b.split()) / 10)


def _inverted_anchors(d: str, a: str, b: str, va: float, vb: float) -> str:
    # Reads the scale backwards: prefers the worse prompt.
    return _fair(d, a, b, -va, -vb)


def _intransitive(d: str, a: str, b: str, va: float, vb: float) -> str:
    # Deterministic coin per unordered pair, consistent across orders: no position bias,
    # but no underlying scale either, so triads cycle about a quarter of the time.
    x, y = sorted((a, b))
    coin = hashlib.sha256(f"{d}|{x}|{y}".encode()).digest()[0] % 2 == 0
    winner = x if coin else y
    return "A" if winner == a else "B"


class _ScriptedJudge(LLMClient):
    def __init__(self, judge: Judge, *, fail_every: int = 0, garbage_every: int = 0) -> None:
        self.judge = judge
        self.calls = 0
        self.fail_every = fail_every
        self.garbage_every = garbage_every
        self.systems: set[str] = set()

    async def acomplete(  # type: ignore[override]
        self, messages, model, max_tokens=1024, temperature=0.7
    ) -> LLMResponse:
        self.calls += 1
        self.systems.add(messages[0]["content"])
        if self.fail_every and self.calls % self.fail_every == 0:
            raise RuntimeError("judge timeout")
        if self.garbage_every and self.calls % self.garbage_every == 0:
            content = "I think A is better."
        else:
            m = _MSG_RE.match(messages[1]["content"])
            assert m, messages[1]["content"]
            dim, a, b = m.group(1), m.group(2), m.group(3)
            winner = self.judge(dim, a, b, _value(dim, a), _value(dim, b))
            content = json.dumps({"winner": winner, "reason": "scripted"})
        return LLMResponse(
            content=content, model=model, latency_ms=1, prompt_tokens=50, completion_tokens=10
        )


def _run(judge: Judge, *, length_probe: bool = False, **kw: int) -> PairwiseRun:
    plan = plan_comparisons(_CAL.items, _ANCHORS, length_probe=length_probe)
    client = _ScriptedJudge(judge, **kw)
    comparisons = asyncio.run(collect_comparisons(client, plan, model="scripted"))
    return new_run(
        comparisons,
        set_version=_CAL.version,
        anchors=_ANCHORS,
        model_id="scripted",
        length_probe=length_probe,
    )


@pytest.fixture(scope="module")
def fair_run() -> PairwiseRun:
    return _run(_fair, length_probe=True)


# ---------------------------------------------------------------------------
# Anchors
# ---------------------------------------------------------------------------


class TestAnchors:
    def test_every_anchor_is_the_rubric_example_verbatim(self) -> None:
        rubric = " ".join(_RUBRIC.read_text(encoding="utf-8").split())
        for a in _ANCHORS.anchors:
            assert f'- {int(a.value)}: "{a.prompt}"' in rubric, a.anchor_id

    def test_three_anchors_per_sub_dimension_at_2_5_8(self) -> None:
        assert _ANCHORS.rubric_version == _CAL.rubric_version
        for d in SUB_DIMENSIONS:
            assert [a.value for a in _ANCHORS.for_dimension(d)] == [2, 5, 8]

    def _write(self, tmp_path: Path, anchors: list[dict]) -> Path:  # type: ignore[type-arg]
        doc = {"version": "anchors-x", "rubric_version": "bars-v1", "anchors": anchors}
        anchor_set_path("x", tmp_path).write_text(json.dumps(doc), encoding="utf-8")
        return tmp_path

    def _full(self) -> list[dict]:  # type: ignore[type-arg]
        return [a.model_dump() for a in _ANCHORS.anchors]

    def test_duplicate_ids_rejected(self, tmp_path: Path) -> None:
        anchors = self._full()
        anchors[1]["anchor_id"] = anchors[0]["anchor_id"]
        with pytest.raises(ValueError, match="duplicate"):
            load_anchor_set("x", self._write(tmp_path, anchors))

    def test_a_sub_dimension_needs_two_anchors(self, tmp_path: Path) -> None:
        anchors = [a for a in self._full() if a["anchor_id"] not in ("clarity-2", "clarity-5")]
        with pytest.raises(ValueError, match="at least two clarity"):
            load_anchor_set("x", self._write(tmp_path, anchors))

    def test_equal_values_rejected(self, tmp_path: Path) -> None:
        anchors = self._full()
        anchors[1]["value"] = anchors[0]["value"]
        with pytest.raises(ValueError, match="same value"):
            load_anchor_set("x", self._write(tmp_path, anchors))

    def test_missing_set(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_anchor_set("nope", tmp_path)


# ---------------------------------------------------------------------------
# Plan and prompt
# ---------------------------------------------------------------------------


class TestPlan:
    @pytest.mark.parametrize("probe", [False, True])
    def test_size_matches_plan(self, probe: bool) -> None:
        plan = plan_comparisons(_CAL.items, _ANCHORS, length_probe=probe)
        assert len(plan) == plan_size(len(_CAL.items), _ANCHORS, length_probe=probe)
        assert len(plan) == (738 if probe else 558)

    def test_every_pair_is_asked_in_both_orders(self) -> None:
        plan = plan_comparisons(_CAL.items, _ANCHORS, length_probe=True)
        asked = {(c.sub_dimension, c.first_id, c.second_id) for c in plan}
        assert len(asked) == len(plan)
        for d, a, b in asked:
            assert (d, b, a) in asked

    def test_items_only_meet_their_sub_dimensions_anchors(self) -> None:
        for c in plan_comparisons(_CAL.items, _ANCHORS):
            for pid in (c.first_id, c.second_id):
                if pid.split("-")[0] in SUB_DIMENSIONS:
                    assert pid.startswith(c.sub_dimension)

    def test_padded_prompt_is_the_same_prompt_plus_filler(self) -> None:
        padded = [
            c
            for c in plan_comparisons(_CAL.items, _ANCHORS, length_probe=True)
            if c.first_id.endswith(PADDED_SUFFIX)
        ]
        assert len(padded) == 3 * len(_CAL.items)
        for c in padded:
            assert c.first_text == c.second_text + LENGTH_FILLER

    def test_prompt_never_reveals_anchor_values_or_ids(self) -> None:
        for c in plan_comparisons(_CAL.items, _ANCHORS)[:50]:
            from services.evaluator.pairwise import format_comparison

            text = format_comparison(c)
            assert "anchor" not in text.lower()
            assert c.first_id not in text and c.second_id not in text
        assert "anchor" not in PAIRWISE_SYSTEM_PROMPT.lower()

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ('{"winner": "A", "reason": "x"}', "A"),
            ('{"winner": "tie"}', "tie"),
            ('```json\n{"winner": "B"}\n```', "B"),
            ('{"winner": "C"}', None),
            ('{"winner": 1}', None),
            ("A is better", None),
            ("[1, 2]", None),
        ],
    )
    def test_parse_verdict(self, raw: str, expected: str | None) -> None:
        assert parse_verdict(raw) == expected


# ---------------------------------------------------------------------------
# Bradley-Terry fit
# ---------------------------------------------------------------------------


def _records_from(results: list[tuple[str, str, float]]) -> dict[tuple[str, str], PairRecord]:
    comps = []
    for a, b, s in results:
        verdict = {1.0: "A", 0.0: "B", 0.5: "tie"}[s]
        comps.append(Comparison(sub_dimension="clarity", first_id=a, second_id=b, verdict=verdict))
    return pair_records(comps, "clarity")


class TestBradleyTerry:
    def test_recovers_known_strengths(self) -> None:
        rng = random.Random(7)
        true = {"p0": -2.0, "p1": -0.7, "p2": 0.0, "p3": 0.9, "p4": 2.2}
        players = list(true)
        results = []
        for i, a in enumerate(players):
            for b in players[i + 1 :]:
                for _ in range(400):
                    p = 1 / (1 + math.exp(true[b] - true[a]))
                    results.append((a, b, 1.0 if rng.random() < p else 0.0))
        fit = fit_bradley_terry(_records_from(results), players, prior_sd=100.0)
        assert fit.converged
        shift = sum(fit.theta.values()) / len(players)
        for p in players:
            assert fit.theta[p] - shift == pytest.approx(true[p], abs=0.15)
            assert 0 < fit.contrast_se(p, players) < 0.2
        assert fit.se["p0"] > 10  # the location itself is only fixed by the (wide) prior

    def test_symmetric_record_gives_equal_strengths(self) -> None:
        results = [("a", "b", 1.0), ("b", "a", 1.0), ("a", "b", 0.5)]
        fit = fit_bradley_terry(_records_from(results), ["a", "b"])
        assert fit.theta["a"] == pytest.approx(fit.theta["b"], abs=1e-9)

    def test_perfect_record_stays_finite(self) -> None:
        results = [("a", "b", 1.0)] * 20
        fit = fit_bradley_terry(_records_from(results), ["a", "b"])
        assert fit.converged
        assert 0 < fit.theta["a"] < 10 and -10 < fit.theta["b"] < 0

    def test_a_tie_is_half_a_win_each(self) -> None:
        ties = fit_bradley_terry(_records_from([("a", "b", 0.5)] * 2), ["a", "b"])
        split = fit_bradley_terry(_records_from([("a", "b", 1.0), ("a", "b", 0.0)]), ["a", "b"])
        assert ties.theta == pytest.approx(split.theta)

    def test_unconnected_player_sits_at_the_prior_mean(self) -> None:
        fit = fit_bradley_terry(_records_from([("a", "b", 1.0)]), ["a", "b", "c"])
        assert fit.theta["c"] == pytest.approx(0.0)
        assert fit.se["c"] == pytest.approx(2.5)

    def test_turning_a_loss_into_a_win_never_lowers_strength(self) -> None:
        rng = random.Random(11)
        players = ["a", "b", "c", "d"]
        for _ in range(30):
            results = [
                (x, y, rng.choice([0.0, 0.5, 1.0]))
                for i, x in enumerate(players)
                for y in players[i + 1 :]
                for _ in range(2)
            ]
            before = fit_bradley_terry(_records_from(results), players).theta["a"]
            idx = next((k for k, r in enumerate(results) if r[0] == "a" and r[2] < 1.0), None)
            if idx is None:
                continue
            x, y, s = results[idx]
            results[idx] = (x, y, s + 0.5)
            after = fit_bradley_terry(_records_from(results), players).theta["a"]
            assert after >= before - 1e-9


# ---------------------------------------------------------------------------
# Brackets, Spearman, position stats
# ---------------------------------------------------------------------------


class TestBracket:
    anchors = _ANCHORS.for_dimension("clarity")

    def _b(self, s2: float, s5: float, s8: float) -> tuple[float | None, float | None, bool]:
        recs = _records_from(
            [("x", "clarity-2", s2), ("x", "clarity-5", s5), ("x", "clarity-8", s8)]
        )  # noqa: E501
        return bracket(recs, "x", self.anchors)

    def test_between_two_anchors(self) -> None:
        assert self._b(1.0, 1.0, 0.0) == (5, 8, True)

    def test_above_every_anchor_is_open_ended(self) -> None:
        assert self._b(1.0, 1.0, 1.0) == (8, None, True)

    def test_below_every_anchor_is_open_ended(self) -> None:
        assert self._b(0.0, 0.0, 0.0) == (None, 2, True)

    def test_a_tie_pins_the_value(self) -> None:
        assert self._b(1.0, 0.5, 0.0) == (5, 5, True)

    def test_beating_a_high_anchor_but_losing_to_a_low_one_is_inconsistent(self) -> None:
        assert self._b(0.0, 1.0, 1.0) == (None, None, False)

    def test_no_comparisons_is_unbounded(self) -> None:
        assert bracket({}, "x", self.anchors) == (None, None, True)


class TestSpearman:
    def test_perfect_and_reversed(self) -> None:
        assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
        assert spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)

    def test_ties_use_average_ranks(self) -> None:
        # ranks x = 1, 2.5, 2.5, 4 ; y = 1, 2, 3, 4  -> rho = 0.9487
        assert spearman([1, 2, 2, 3], [1, 2, 3, 4]) == pytest.approx(0.948683, abs=1e-6)

    def test_undefined(self) -> None:
        assert spearman([1, 2], [1, 2]) is None
        assert spearman([1, 1, 1], [1, 2, 3]) is None


class TestPositionStats:
    def test_counts_agreement_and_first_slot(self) -> None:
        comps = [
            Comparison(sub_dimension="clarity", first_id="a", second_id="b", verdict="A"),
            Comparison(sub_dimension="clarity", first_id="b", second_id="a", verdict="B"),
            Comparison(sub_dimension="clarity", first_id="a", second_id="c", verdict="A"),
            Comparison(sub_dimension="clarity", first_id="c", second_id="a", verdict="A"),
            Comparison(sub_dimension="clarity", first_id="b", second_id="c", verdict="tie"),
            Comparison(sub_dimension="clarity", first_id="c", second_id="b", verdict=None),
        ]
        stats = position_stats(comps, "clarity")
        assert stats.n_pairs_both_orders == 2  # b-c has only one usable verdict
        assert stats.consistency == 0.5  # a-b agrees, a-c flips with the order
        assert stats.n_decisive == 4
        assert stats.first_slot_rate == 0.75


# ---------------------------------------------------------------------------
# End to end with scripted judges
# ---------------------------------------------------------------------------


class TestAudit:
    def test_fair_judge_passes_every_check(self, fair_run: PairwiseRun) -> None:
        report = analyze(fair_run, _CAL.items, _ANCHORS, absolute=_ITEM_TRUTH)
        assert report.flags == []
        assert report.n_failed == 0
        assert report.position.consistency == 1.0
        for d in report.dimensions:
            assert d.anchors_ordered
            assert d.intransitive_rate == 0.0
            assert d.length_padded_score == 0.5
            assert d.vs_absolute is not None and d.vs_absolute.spearman is not None
            assert d.vs_absolute.spearman > 0.9
            assert d.vs_absolute.bracket_hit_rate == 1.0

    def test_brackets_contain_the_truth(self, fair_run: PairwiseRun) -> None:
        report = analyze(fair_run, _CAL.items, _ANCHORS)
        for e in report.items:
            truth = _ITEM_TRUTH[e.item_id][e.sub_dimension]
            assert e.bracket_consistent
            if e.bracket_low is not None:
                assert truth >= e.bracket_low - 0.5
            if e.bracket_high is not None:
                assert truth <= e.bracket_high + 0.5

    def test_scores_are_on_the_rubric_scale_and_ordered(self, fair_run: PairwiseRun) -> None:
        report = analyze(fair_run, _CAL.items, _ANCHORS)
        for d in SUB_DIMENSIONS:
            est = {e.item_id: e for e in report.items if e.sub_dimension == d}
            for e in est.values():
                assert e.score is not None and 0 <= e.score <= 10
                assert e.score_se is not None and e.score_se > 0
            for a in est.values():
                for b in est.values():
                    if _ITEM_TRUTH[a.item_id][d] > _ITEM_TRUTH[b.item_id][d] + 3:
                        assert a.score >= b.score  # type: ignore[operator]

    @pytest.mark.parametrize("judge", [_position_biased, _second_slot])
    def test_position_bias_is_caught(self, judge: Judge) -> None:
        report = analyze(_run(judge), _CAL.items, _ANCHORS)
        assert any(f.startswith("position bias") for f in report.flags)
        assert report.position.consistency is not None and report.position.consistency < 0.8

    def test_length_bias_is_caught_only_by_the_probe(self) -> None:
        report = analyze(_run(_length_biased, length_probe=True), _CAL.items, _ANCHORS)
        length_flags = [f for f in report.flags if "length bias" in f]
        assert length_flags and all("prefers" in f for f in length_flags)
        assert not any(f.startswith("position bias") for f in report.flags)
        without = analyze(_run(_length_biased), _CAL.items, _ANCHORS)
        assert not any("length bias" in f for f in without.flags)

    def test_inverted_scale_breaks_anchor_order(self) -> None:
        report = analyze(_run(_inverted_anchors), _CAL.items, _ANCHORS)
        for d in report.dimensions:
            assert not d.anchors_ordered
        assert all(e.score is None for e in report.items)
        assert sum("anchors in order" in f for f in report.flags) == 3

    def test_intransitive_judge_is_caught(self) -> None:
        report = analyze(_run(_intransitive), _CAL.items, _ANCHORS)
        assert any("triads are cycles" in f for f in report.flags)
        assert report.position.consistency == 1.0  # no order effect, just no scale

    def test_disagreement_with_the_absolute_judge_is_flagged(self, fair_run: PairwiseRun) -> None:
        reversed_truth = {
            i: {d: 10.0 - v for d, v in dims.items()} for i, dims in _ITEM_TRUTH.items()
        }
        report = analyze(fair_run, _CAL.items, _ANCHORS, absolute=reversed_truth)
        assert sum("disagree on order" in f for f in report.flags) == 3
        hit = report.vs_absolute.bracket_hit_rate  # type: ignore[union-attr]
        assert hit is not None and hit < 0.5
        assert report.vs_absolute is not None and report.vs_absolute.spearman < 0  # type: ignore[operator]

    def test_failed_and_garbled_calls_are_counted_not_fatal(self) -> None:
        run = _run(_fair, fail_every=10, garbage_every=7)
        report = analyze(run, _CAL.items, _ANCHORS)
        assert report.n_failed == sum(1 for c in run.comparisons if c.verdict is None) > 0
        assert any("failed or were unparseable" in f for f in report.flags)
        assert all(d.anchors_ordered for d in report.dimensions)

    def test_replay_miss_propagates(self) -> None:
        class _Miss(_ScriptedJudge):
            async def acomplete(self, messages, model, max_tokens=1024, temperature=0.7):  # type: ignore[override]
                raise CassetteMissError("changed input")

        plan = plan_comparisons(_CAL.items[:1], _ANCHORS)
        with pytest.raises(CassetteMissError):
            asyncio.run(collect_comparisons(_Miss(_fair), plan, model="m"))

    def test_judge_sees_only_the_pairwise_prompt(self) -> None:
        client = _ScriptedJudge(_fair)
        asyncio.run(
            collect_comparisons(client, plan_comparisons(_CAL.items[:2], _ANCHORS), model="m")
        )
        assert client.systems == {PAIRWISE_SYSTEM_PROMPT}
        assert client.calls == plan_size(2, _ANCHORS)


# ---------------------------------------------------------------------------
# Persistence and the Calibration Studio
# ---------------------------------------------------------------------------


class TestPersistenceAndCalibration:
    def test_run_round_trips(self, fair_run: PairwiseRun, tmp_path: Path) -> None:
        path = save_pairwise_run(fair_run, tmp_path)
        assert path.name == "scripted__anchors-v1.json"
        loaded = load_pairwise_run("v1", "scripted", "anchors-v1", tmp_path)
        assert loaded == fair_run
        assert load_pairwise_run("v1", "other", "anchors-v1", tmp_path) is None

    def test_sme_medians(self) -> None:
        def r(rater: str, item: str, c: int, s: int, x: int) -> SmeRating:
            return SmeRating(
                rater_id=rater, item_id=item, clarity=c, specificity=s, context_richness=x
            )

        ratings = [
            r("r1", "cal-001", 2, 3, 1),
            r("r2", "cal-001", 4, 3, 2),
            r("r1", "ghost", 9, 9, 9),
        ]
        assert sme_medians(_CAL, ratings) == {
            "cal-001": {"clarity": 3.0, "specificity": 3.0, "context_richness": 1.5}
        }

    def test_summary_reaches_the_calibration_report(self, fair_run: PairwiseRun) -> None:
        ratings = [
            SmeRating(
                rater_id=r,
                item_id=i.item_id,
                clarity=round(_ITEM_TRUTH[i.item_id]["clarity"]),
                specificity=round(_ITEM_TRUTH[i.item_id]["specificity"]),
                context_richness=round(_ITEM_TRUTH[i.item_id]["context_richness"]),
            )
            for r in ("r1", "r2")
            for i in _CAL.items
        ]
        report = analyze(fair_run, _CAL.items, _ANCHORS, sme=sme_medians(_CAL, ratings))
        summary = calibration_summary(report, fair_run)
        assert summary.vs_sme_spearman is not None and summary.vs_sme_spearman > 0.9
        assert summary.vs_sme_bracket_hit_rate == 1.0
        assert set(summary.by_sub_dimension) == set(SUB_DIMENSIONS)
        cal_report = calibration_report(_CAL, ratings, None, pairwise=summary)
        assert cal_report.pairwise == summary
        dumped = cal_report.model_dump()["pairwise"]
        assert "items" not in dumped  # aggregates only, safe for an unfinished rater


def test_anchor_set_type_is_exported() -> None:
    assert isinstance(_ANCHORS, AnchorSet)
    assert isinstance(_CAL.items[0], CalibrationItem)
