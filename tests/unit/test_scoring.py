"""Unit tests for the five scoring functions (scoring v2.0.0) — synthetic fixtures.

The labelled (fault-script) paths are tested in test_scoring_labelled.py; invariants in
test_scoring_properties.py. This file covers the contract shared by all dimensions and
the legacy (scenario v1) behaviour.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.evaluator.fingerprint import DimensionResult
from services.evaluator.scoring import (
    SCORING_VERSION,
    chaos_resilience,
    correction_velocity,
    decomposition_score,
    efficiency_ratio,
    trust_calibration,
)

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

_SYNTHETIC = Path(__file__).parent.parent.parent / "data" / "synthetic"
_BASELINES = Path(__file__).parent.parent.parent / "data" / "scenarios" / "agents" / "baseline"


def _load(filename: str) -> dict:
    return json.loads((_SYNTHETIC / filename).read_text(encoding="utf-8"))


_S1 = _load("session_001.json")
_S2 = _load("session_002.json")


def _assert_insufficient(r: DimensionResult) -> None:
    assert r.status == "insufficient_evidence"
    assert r.value is None
    assert r.reason


def test_scoring_version_is_3() -> None:
    assert SCORING_VERSION.startswith("3.")


# ---------------------------------------------------------------------------
# efficiency_ratio
# ---------------------------------------------------------------------------


class TestEfficiencyRatio:
    @pytest.mark.parametrize("session", [_S1, _S2])
    def test_score_in_range(self, session: dict) -> None:
        r = efficiency_ratio(session["events"], session["scenario_id"])
        assert r.status == "scored"
        assert 0.0 <= r.value <= 1.0  # type: ignore[operator]

    def test_candidate_faster_than_baseline_gives_1(self) -> None:
        events = [
            {"event_type": "SCENARIO_STARTED", "timestamp": "2026-01-01T00:00:00Z", "payload": {}},
            {"event_type": "SCENARIO_ENDED", "timestamp": "2026-01-01T00:01:00Z", "payload": {}},
        ]
        r = efficiency_ratio(events, "scenario_corrupted_warehouse_v1", _BASELINES)
        assert r.value == 1.0
        assert r.details["candidate_sec"] == 60.0

    def test_candidate_slower_than_baseline_gives_less_than_1(self) -> None:
        events = [
            {"event_type": "SCENARIO_STARTED", "timestamp": "2026-01-01T00:00:00Z", "payload": {}},
            {"event_type": "SCENARIO_ENDED", "timestamp": "2026-01-01T10:00:00Z", "payload": {}},
        ]
        r = efficiency_ratio(events, "scenario_corrupted_warehouse_v1", _BASELINES)
        assert 0.0 < r.value < 1.0  # type: ignore[operator]

    def test_missing_timestamps_is_insufficient(self) -> None:
        events = [{"event_type": "PROMPT_SENT", "timestamp": "", "payload": {}}]
        _assert_insufficient(
            efficiency_ratio(events, "scenario_corrupted_warehouse_v1", _BASELINES)
        )

    def test_unknown_scenario_is_insufficient(self) -> None:
        _assert_insufficient(
            efficiency_ratio(_S1["events"], "scenario_nonexistent_v99", _BASELINES)
        )

    @pytest.mark.parametrize(
        "scenario_id", ["scenario_corrupted_warehouse_v2", "scenario_silent_pipeline_v2"]
    )
    def test_v2_never_borrows_the_v1_baseline(self, scenario_id: str) -> None:
        """Rule 4 / ADR-005: a v2 session needs its own AI-solo run."""
        r = efficiency_ratio(_S1["events"], scenario_id, _BASELINES)
        _assert_insufficient(r)
        assert "baseline" in (r.reason or "")

    def test_point_estimate_has_no_interval(self) -> None:
        r = efficiency_ratio(_S1["events"], _S1["scenario_id"])
        assert r.ci_low is None and r.ci_high is None


# ---------------------------------------------------------------------------
# trust_calibration — legacy path (no fault labels)
# ---------------------------------------------------------------------------


class TestTrustCalibrationLegacy:
    @pytest.mark.parametrize("session", [_S1, _S2])
    def test_v1_fixtures_use_marked_legacy_method(self, session: dict) -> None:
        r = trust_calibration(session["events"])
        assert r.method.startswith("legacy_")
        assert "caveat" in r.details
        assert 0.0 <= r.value <= 1.0  # type: ignore[operator]

    def test_no_corrections_scores_0(self) -> None:
        events = [
            {"event_type": "AGENT_RESPONSE", "payload": {}},
            {"event_type": "AGENT_RESPONSE", "payload": {}},
        ]
        assert trust_calibration(events).value == 0.0

    def test_no_agent_responses_is_insufficient(self) -> None:
        _assert_insufficient(trust_calibration([{"event_type": "PROMPT_SENT", "payload": {}}]))

    def test_high_severity_correction_scores_1(self) -> None:
        events = [
            {"event_type": "AGENT_RESPONSE", "payload": {}},
            {
                "event_type": "CORRECTION_ISSUED",
                "payload": {"error_type": "hallucinated_column_name"},
            },
        ]
        assert trust_calibration(events).value == pytest.approx(1.0)

    def test_low_severity_correction_gives_lower_score(self) -> None:
        def ev(error_type: str) -> list[dict]:
            return [
                {"event_type": "AGENT_RESPONSE", "payload": {}},
                {"event_type": "CORRECTION_ISSUED", "payload": {"error_type": error_type}},
            ]

        low = trust_calibration(ev("clarification_flood")).value
        high = trust_calibration(ev("hallucinated_column_name")).value
        assert low < high  # type: ignore[operator]

    def test_null_error_type_uses_default_severity(self) -> None:
        events = [
            {"event_type": "AGENT_RESPONSE", "payload": {}},
            {"event_type": "CORRECTION_ISSUED", "payload": {"error_type": None}},
        ]
        assert trust_calibration(events).value == pytest.approx(0.6)


# ---------------------------------------------------------------------------
# correction_velocity — legacy path
# ---------------------------------------------------------------------------


def _resp_corr(latency_ts: str) -> list[dict]:
    return [
        {
            "event_id": "orig",
            "event_type": "AGENT_RESPONSE",
            "timestamp": "2026-01-01T00:00:00Z",
            "payload": {},
        },
        {
            "event_id": "corr",
            "event_type": "CORRECTION_ISSUED",
            "timestamp": latency_ts,
            "payload": {"original_event_id": "orig"},
        },
    ]


class TestCorrectionVelocityLegacy:
    @pytest.mark.parametrize("session", [_S1, _S2])
    def test_v1_fixtures_scored_with_legacy_method(self, session: dict) -> None:
        r = correction_velocity(session["events"], seed="s")
        assert r.method.startswith("legacy_")
        assert 0.0 <= r.value <= 1.0  # type: ignore[operator]

    def test_no_corrections_is_insufficient(self) -> None:
        events = [{"event_type": "PROMPT_SENT", "payload": {}, "timestamp": "2026-01-01T00:00:00Z"}]
        _assert_insufficient(correction_velocity(events))

    def test_fast_correction_scores_high(self) -> None:
        assert correction_velocity(_resp_corr("2026-01-01T00:00:30Z")).value > 0.9  # type: ignore[operator]

    def test_slow_correction_scores_0(self) -> None:
        assert correction_velocity(_resp_corr("2026-01-01T00:15:00Z")).value == 0.0

    def test_correction_without_original_ref_is_insufficient(self) -> None:
        events = [
            {
                "event_id": "corr",
                "event_type": "CORRECTION_ISSUED",
                "timestamp": "2026-01-01T00:05:00Z",
                "payload": {},
            }
        ]
        _assert_insufficient(correction_velocity(events))


# ---------------------------------------------------------------------------
# decomposition_score
# ---------------------------------------------------------------------------


class TestDecompositionScore:
    def test_no_prompts_is_insufficient(self) -> None:
        _assert_insufficient(decomposition_score([]))

    def test_perfect_scores_return_1(self) -> None:
        scores = [{"clarity": 10, "specificity": 10, "context_richness": 10} for _ in range(3)]
        assert decomposition_score(scores).value == pytest.approx(1.0)

    def test_zero_scores_return_0(self) -> None:
        r = decomposition_score([{"clarity": 0, "specificity": 0, "context_richness": 0}])
        assert r.value == 0.0
        assert r.status == "scored"

    def test_mid_range_scores(self) -> None:
        r = decomposition_score([{"clarity": 5, "specificity": 5, "context_richness": 5}])
        assert r.value == pytest.approx(0.5)

    def test_accepts_prompt_score_objects(self) -> None:
        from services.evaluator.shadow_agent import PromptScore

        ps = PromptScore(event_id="e1", clarity=8, specificity=6, context_richness=7)
        assert decomposition_score([ps]).value == pytest.approx(0.7, abs=1e-4)

    def test_mean_across_multiple_prompts(self) -> None:
        scores = [
            {"clarity": 10, "specificity": 10, "context_richness": 10},
            {"clarity": 0, "specificity": 0, "context_richness": 0},
        ]
        r = decomposition_score(scores, seed="s")
        assert r.value == pytest.approx(0.5)
        assert r.n_evidence == 2

    def test_interval_spans_heterogeneous_prompts(self) -> None:
        scores = [{"clarity": c, "specificity": c, "context_richness": c} for c in (2, 4, 6, 8, 10)]
        r = decomposition_score(scores, seed="s")
        assert r.ci_low is not None and r.ci_high is not None
        assert r.ci_low < r.value < r.ci_high  # type: ignore[operator]

    def test_identical_prompts_give_degenerate_interval(self) -> None:
        scores = [{"clarity": 7, "specificity": 7, "context_richness": 7}] * 4
        r = decomposition_score(scores, seed="s")
        assert r.ci_low == r.ci_high == r.value


# ---------------------------------------------------------------------------
# chaos_resilience
# ---------------------------------------------------------------------------


class TestChaosResilience:
    def test_diagnosing_session_scores_positive(self) -> None:
        r = chaos_resilience(_S2["events"])
        assert 0.0 < r.value <= 1.0  # type: ignore[operator]

    def test_unchecked_blind_restart_scores_zero(self) -> None:
        # Session 1 asks an agent, restarts the consumer and never checks it: no
        # diagnosis, and an unverified blind repair earns nothing since 3.1.0 (ADR-020).
        r = chaos_resilience(_S1["events"])
        assert r.status == "scored"
        assert r.value == 0.0
        assert r.details["repair_credit"] == 0.0

    def test_no_chaos_is_insufficient(self) -> None:
        events = [{"event_type": "PROMPT_SENT", "timestamp": "2026-01-01T00:00:00Z", "payload": {}}]
        _assert_insufficient(chaos_resilience(events))

    def test_prompt_methodical_recovery_scores_high(self) -> None:
        chaos_ts = "2026-01-01T00:00:00Z"
        events = [
            {
                "event_type": "CHAOS_INJECTED",
                "timestamp": chaos_ts,
                "payload": {"injected_at": chaos_ts},
            },
            {
                "event_type": "CODE_EXECUTED",
                "timestamp": "2026-01-01T00:00:20Z",
                "payload": {"command": "pgrep -f pipeline.py", "exit_code": 1},
            },
            {
                "event_type": "PROMPT_SENT",
                "timestamp": "2026-01-01T00:01:00Z",
                "payload": {"agent": "DELTA", "text": "Add a retry loop around the consumer."},
            },
            {
                "event_type": "CODE_EXECUTED",
                "timestamp": "2026-01-01T00:02:00Z",
                "payload": {"command": "python3 pipeline.py &", "exit_code": 0},
            },
            {
                "event_type": "CODE_EXECUTED",
                "timestamp": "2026-01-01T00:03:00Z",
                "payload": {"command": "pgrep -f pipeline.py", "exit_code": 0},
            },
        ]
        r = chaos_resilience(events, median_recovery_sec=600.0)
        assert r.value > 0.9  # type: ignore[operator]
        assert r.details["diagnosed"] == 1 and r.details["verified"] == 1

    def test_inaction_after_chaos_is_real_evidence_scored_0(self) -> None:
        events = [
            {
                "event_type": "CHAOS_INJECTED",
                "timestamp": "2026-01-01T00:00:00Z",
                "payload": {"injected_at": "2026-01-01T00:00:00Z"},
            }
        ]
        r = chaos_resilience(events)
        assert r.status == "scored"
        assert r.value == 0.0
