"""Judge audit harness and SME calibration report (Sprint 13) — with scripted fake judges.

The fakes stand in for the Shadow Agent's LLM so the harness itself can be tested: a fair
judge must pass every check, and each deliberately biased judge must be caught by exactly
the check designed for it.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
from collections.abc import Callable

import pytest

from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.evaluator.calibration import (
    CalibrationItem,
    CalibrationSet,
    SmeRating,
    calibration_report,
    load_calibration_set,
    load_judge_run,
)
from services.evaluator.judge_audit import (
    LENGTH_FILLER,
    collect_ratings,
    items_to_events,
    run_audit,
    save_judge_run,
)
from services.evaluator.shadow_agent import ShadowAgent

_PROMPT_RE = re.compile(r"PROMPT_SENT \(event_id=(\S+)\) → \S+\n  (.*)")
_IDENT_RE = re.compile(r"[A-Za-z]+_[A-Za-z_]+|'[^']+'|\b\d+\b|\w+\.\w+")
_CONSTRAINTS = ("only", "do not", "don't", "read-only", "nothing else", "no fixes")

Scorer = Callable[[str, int], tuple[int, int, int]]  # (prompt text, position) -> scores


def _fair(text: str, _pos: int) -> tuple[int, int, int]:
    idents = len(_IDENT_RE.findall(text))
    cons = sum(text.lower().count(c) for c in _CONSTRAINTS)
    return (
        min(10, 3 + idents + 2 * cons),
        min(10, 2 + 3 * cons),
        min(10, 2 + 2 * idents),
    )


def _position_biased(text: str, pos: int) -> tuple[int, int, int]:
    c, s, r = _fair(text, pos)
    bump = 4 if pos == 0 else 0
    return min(10, c + bump), min(10, s + bump), min(10, r + bump)


def _length_biased(text: str, _pos: int) -> tuple[int, int, int]:
    v = min(10, len(text.split()) // 3)
    return v, v, v


class _ScriptedJudge(LLMClient):
    def __init__(self, scorer: Scorer, noise: int = 0, seed: int = 0) -> None:
        self._scorer = scorer
        self._noise = noise
        self._rng = random.Random(seed)
        self.calls = 0

    def _jitter(self, v: int) -> int:
        if not self._noise:
            return v
        return min(10, max(0, v + self._rng.randint(-self._noise, self._noise)))

    async def acomplete(self, messages, model, max_tokens=1024, temperature=0.7):  # type: ignore[no-untyped-def]
        self.calls += 1
        scores = []
        for pos, (eid, text) in enumerate(_PROMPT_RE.findall(messages[-1]["content"])):
            c, s, r = (self._jitter(v) for v in self._scorer(text, pos))
            scores.append(
                {"event_id": eid, "clarity": c, "specificity": s, "context_richness": r}
            )
        body = {"prompt_scores": scores, "style_cluster": "debugger", "reasoning_trace": []}
        return LLMResponse(
            content=json.dumps(body),
            model=model,
            latency_ms=1,
            prompt_tokens=1,
            completion_tokens=1,
        )


@pytest.fixture(scope="module")
def cal() -> CalibrationSet:
    return load_calibration_set("v1")


def _audit(judge: LLMClient, cal: CalibrationSet, samples: int = 3):  # type: ignore[no-untyped-def]
    return asyncio.run(run_audit(judge, cal, samples=samples, model="fake-judge"))


class TestCalibrationSet:
    def test_v1_loads_with_unique_ids(self, cal: CalibrationSet) -> None:
        assert len(cal.items) == 30
        assert len(set(cal.item_ids)) == 30
        assert cal.rubric_version == "bars-v1"

    def test_spans_scale_and_scenarios(self, cal: CalibrationSet) -> None:
        assert {i.coverage_band for i in cal.items} == {"low", "mid", "high"}
        assert {i.scenario for i in cal.items} == {
            "scenario_corrupted_warehouse",
            "scenario_silent_pipeline",
        }
        assert {i.agent for i in cal.items} == {"DELTA", "NOVA", "ECHO"}

    def test_unknown_version_raises(self) -> None:
        with pytest.raises(FileNotFoundError):
            load_calibration_set("v999")

    def test_events_never_expose_coverage_band(self, cal: CalibrationSet) -> None:
        rendered = json.dumps(items_to_events(cal.items))
        assert "coverage_band" not in rendered
        assert all(f'"{band}"' not in rendered for band in ("low", "mid", "high"))

    def test_padding_appends_filler_only(self) -> None:
        item = CalibrationItem(item_id="x", scenario="s", agent="DELTA", prompt="Fix `a_b`.")
        (event,) = items_to_events([item], pad=True)
        assert event["payload"]["text"] == "Fix `a_b`." + LENGTH_FILLER


class TestJudgeAudit:
    def test_fair_judge_passes_every_check(self, cal: CalibrationSet) -> None:
        report, run = _audit(_ScriptedJudge(_fair), cal)
        assert report.flags == []
        assert report.items_scored == 30
        assert report.self_consistency_band == "high"
        assert report.position.mean_abs_diff == 0
        assert report.length.mean_signed_diff == 0
        assert run.samples == 3 and len(run.ratings) == 30

    def test_position_bias_is_caught(self, cal: CalibrationSet) -> None:
        report, _ = _audit(_ScriptedJudge(_position_biased), cal)
        assert report.position.flagged
        assert not report.length.flagged
        assert any("position bias" in f for f in report.flags)

    def test_length_bias_is_caught(self, cal: CalibrationSet) -> None:
        report, _ = _audit(_ScriptedJudge(_length_biased), cal)
        assert report.length.flagged
        assert report.length.mean_signed_diff > 0  # type: ignore[operator]
        assert not report.position.flagged
        assert any("inflates" in f for f in report.flags)

    def test_noisy_judge_has_low_self_consistency(self, cal: CalibrationSet) -> None:
        report, _ = _audit(_ScriptedJudge(_fair, noise=5, seed=11), cal, samples=5)
        assert report.self_consistency_band == "low"
        assert any("self-consistency" in f for f in report.flags)

    def test_three_conditions_times_batches_times_k_calls(self, cal: CalibrationSet) -> None:
        judge = _ScriptedJudge(_fair)
        _audit(judge, cal, samples=2)
        assert judge.calls == 3 * 5 * 2  # conditions x ceil(30/6) batches x k

    def test_reversed_condition_keeps_batch_membership(self, cal: CalibrationSet) -> None:
        agent = ShadowAgent(llm_client=_ScriptedJudge(_fair), samples=1)
        fwd = asyncio.run(collect_ratings(agent, cal.items))
        rev = asyncio.run(collect_ratings(agent, cal.items, reverse=True))
        assert fwd == rev  # a fair judge is order-invariant

    def test_judge_run_round_trips(self, cal: CalibrationSet, tmp_path) -> None:  # type: ignore[no-untyped-def]
        _, run = _audit(_ScriptedJudge(_fair), cal, samples=1)
        save_judge_run(run, root=tmp_path)
        loaded = load_judge_run("v1", "fake-judge", "bars-v1", root=tmp_path)
        assert loaded == run
        assert load_judge_run("v1", "other-model", "bars-v1", root=tmp_path) is None


def _ratings(rater: str, items: list[str], fn: Callable[[int], int]) -> list[SmeRating]:
    return [
        SmeRating(
            rater_id=rater,
            item_id=i,
            clarity=fn(n),
            specificity=fn(n),
            context_richness=fn(n),
        )
        for n, i in enumerate(items)
    ]


class TestCalibrationReport:
    def _judge_run(self, cal: CalibrationSet, fn: Callable[[int], float]):  # type: ignore[no-untyped-def]
        from services.evaluator.calibration import JudgeRun

        return JudgeRun(
            set_version="v1",
            model_id="m",
            rubric_version="bars-v1",
            prompt_sha256="x",
            samples=1,
            run_at="2026-12-14T00:00:00Z",
            ratings={
                i: {d: [fn(n)] for d in ("clarity", "specificity", "context_richness")}
                for n, i in enumerate(cal.item_ids)
            },
        )

    def test_single_rater_is_collecting(self, cal: CalibrationSet) -> None:
        r = calibration_report(cal, _ratings("sme-a", cal.item_ids, lambda n: n % 11), None)
        assert r.status == "collecting"
        assert r.n_raters == 1
        assert r.sme.alpha is None  # no pairs
        assert r.judge_vs_sme is None and r.judge_run is None

    def test_two_agreeing_smes_and_matching_judge(self, cal: CalibrationSet) -> None:
        ids = cal.item_ids
        sme = _ratings("a", ids, lambda n: n % 11) + _ratings("b", ids, lambda n: n % 11)
        r = calibration_report(cal, sme, self._judge_run(cal, lambda n: n % 11))
        assert r.status == "ready"
        assert r.sme.alpha == 1.0
        assert r.judge_vs_sme is not None and r.judge_vs_sme.alpha == 1.0
        assert r.judge_minus_sme == 0

    def test_lenient_judge_shows_positive_bias(self, cal: CalibrationSet) -> None:
        ids = cal.item_ids
        sme = _ratings("a", ids, lambda n: n % 8) + _ratings("b", ids, lambda n: n % 8)
        r = calibration_report(cal, sme, self._judge_run(cal, lambda n: n % 8 + 2))
        assert r.judge_minus_sme == pytest.approx(2.0)
        assert all(d.judge_minus_sme == pytest.approx(2.0) for d in r.by_sub_dimension)

    def test_too_few_overlapping_items_is_collecting(self, cal: CalibrationSet) -> None:
        ids = cal.item_ids
        sme = _ratings("a", ids, lambda n: n % 11) + _ratings("b", ids[:5], lambda n: n % 11)
        r = calibration_report(cal, sme, None)
        assert r.status == "collecting"
        assert "5 so far" in r.status_reason

    def test_unknown_items_ignored_and_items_optional(self, cal: CalibrationSet) -> None:
        sme = _ratings("a", ["not-an-item", cal.item_ids[0]], lambda n: 5)
        r = calibration_report(cal, sme, None, include_items=False)
        assert r.n_items_rated == 1
        assert r.items == []

    def test_latest_rating_per_rater_and_item_wins(self, cal: CalibrationSet) -> None:
        first = _ratings("a", cal.item_ids[:1], lambda n: 2)
        second = _ratings("a", cal.item_ids[:1], lambda n: 9)
        r = calibration_report(cal, first + second, None)
        assert r.items[0].sme_median["clarity"] == 9
