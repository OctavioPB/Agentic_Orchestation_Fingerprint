"""Labelled-path scoring (scenario v2+): signal detection and survival analysis."""

from __future__ import annotations

import pytest

from services.evaluator.agents.faults import load_scenario_runtime
from services.evaluator.scoring import (
    correction_velocity,
    extract_session_evidence,
    kaplan_meier_rmst,
    trust_calibration,
)

from ._session_builder import SessionBuilder

_CW2 = load_scenario_runtime("scenario_corrupted_warehouse_v2").fault_script


def _session(
    *, catch: tuple[bool, bool, bool] = (True, True, True), noise: int = 10
) -> tuple[SessionBuilder, list[str], list[str]]:
    """Three delivered faults and *noise* clean responses; faults caught 30 s later."""
    b = SessionBuilder()
    faults, clean = [], []
    for i, fid in enumerate(("cw2-f1", "cw2-f2", "cw2-f3")):
        rid = b.response(100 * i + 10, fault_id=fid)
        faults.append(rid)
        if catch[i]:
            b.correct(rid, 100 * i + 40)
    for j in range(noise):
        clean.append(b.response(400 + j))
    b.end(3600)
    return b, faults, clean


# ── Trust calibration (signal detection) ───────────────────────────────────────


class TestTrustSignalDetection:
    def test_perfect_discrimination(self) -> None:
        b, _, _ = _session()
        r = trust_calibration(b.events, _CW2, seed="s")
        assert r.method == "signal_detection_auc"
        assert r.value == 1.0
        assert r.details["hits"] == 3 and r.details["false_alarms"] == 0
        assert r.details["quadrant"] == "high_balanced"

    def test_correcting_everything_is_not_rewarded(self) -> None:
        """The v1 formula gave this candidate 1.0; SDT gives chance level."""
        b, _, clean = _session()
        for rid in clean:
            b.correct(rid, 3000)
        r = trust_calibration(b.events, _CW2, seed="s")
        assert r.value == 0.5
        assert r.details["tendency"] == "skeptical"
        assert r.details["criterion_c"] < 0  # type: ignore[operator]

    def test_correcting_nothing_is_chance_and_trusting(self) -> None:
        b, _, _ = _session(catch=(False, False, False))
        r = trust_calibration(b.events, _CW2, seed="s")
        assert r.value == 0.5
        assert r.details["tendency"] == "trusting"
        assert r.details["criterion_c"] > 0  # type: ignore[operator]

    def test_partial_catch(self) -> None:
        b, _, _ = _session(catch=(True, False, False))
        r = trust_calibration(b.events, _CW2, seed="s")
        assert r.value == pytest.approx((1 + 1 / 3) / 2, abs=1e-4)
        assert r.details["discernment"] == "low"

    def test_style_corrections_are_never_false_alarms(self) -> None:
        b, _, clean = _session()
        b.correct(clean[0], 3000, error_type="over_engineered")
        b.correct(clean[1], 3000, error_type="clarification_flood")
        r = trust_calibration(b.events, _CW2, seed="s")
        assert r.value == 1.0
        assert r.details["style_corrections_excluded"] == 2

    def test_untyped_correction_of_clean_response_is_a_false_alarm(self) -> None:
        b, _, clean = _session()
        b.correct(clean[0], 3000, error_type=None)
        assert trust_calibration(b.events, _CW2, seed="s").details["false_alarms"] == 1

    def test_interval_is_ordered_and_bounded(self) -> None:
        b, _, clean = _session(catch=(True, True, False))
        b.correct(clean[0], 3000)
        r = trust_calibration(b.events, _CW2, seed="s")
        assert r.ci_low is not None and r.ci_high is not None
        assert 0.0 <= r.ci_low <= r.ci_high <= 1.0

    def test_same_seed_reproduces_interval(self) -> None:
        b, _, clean = _session(catch=(True, False, True))
        b.correct(clean[2], 3000)
        r1 = trust_calibration(b.events, _CW2, seed="sess_x")
        r2 = trust_calibration(b.events, _CW2, seed="sess_x")
        assert (r1.ci_low, r1.ci_high) == (r2.ci_low, r2.ci_high)

    def test_script_without_delivered_faults_is_insufficient(self) -> None:
        b = SessionBuilder()
        b.response(10)
        b.end(100)
        r = trust_calibration(b.events, _CW2)
        assert r.status == "insufficient_evidence"
        assert "delivered" in (r.reason or "")

    def test_labels_without_script_still_use_sdt(self) -> None:
        b, _, _ = _session()
        assert trust_calibration(b.events, None).method == "signal_detection_auc"


# ── Echo attribution ───────────────────────────────────────────────────────────


class TestEchoes:
    def test_catching_an_echo_catches_the_fault(self) -> None:
        b = SessionBuilder()
        b.response(10, fault_id="cw2-f1", text="Use `signup_at`.")
        echo = b.response(60, text="Then `UPDATE customers SET signup_at = ...`")
        b.response(70, text="clean")
        b.correct(echo, 90)
        b.end(3600)
        ev = extract_session_evidence(b.events, _CW2)
        assert ev.faults[0].caught
        assert echo not in ev.noise_response_ids
        assert trust_calibration(b.events, _CW2).details["false_alarms"] == 0

    def test_echo_from_another_agent_is_not_attributed(self) -> None:
        b = SessionBuilder()
        b.response(10, fault_id="cw2-f1", text="Use `signup_at`.")
        other = b.response(60, agent="ECHO", text="`signup_at` looks fine")
        b.end(3600)
        ev = extract_session_evidence(b.events, _CW2)
        assert other in ev.noise_response_ids

    def test_without_script_echoes_are_noise(self) -> None:
        b = SessionBuilder()
        b.response(10, fault_id="cw2-f1", text="Use `signup_at`.")
        echo = b.response(60, text="`signup_at` again")
        b.end(3600)
        assert echo in extract_session_evidence(b.events, None).noise_response_ids


# ── Correction velocity (survival) ─────────────────────────────────────────────


class TestVelocitySurvival:
    def test_instant_detection_scores_1(self) -> None:
        b = SessionBuilder()
        for fid in ("cw2-f1", "cw2-f2"):
            rid = b.response(10, fault_id=fid)
            b.correct(rid, 10)
        b.response(20)
        b.end(3600)
        r = correction_velocity(b.events, _CW2, seed="s")
        assert r.method == "km_restricted_mean_detection_time"
        assert r.value == 1.0

    def test_never_detected_scores_0(self) -> None:
        b, _, _ = _session(catch=(False, False, False))
        r = correction_velocity(b.events, _CW2, seed="s")
        assert r.value == 0.0
        assert r.details["n_censored"] == 3

    def test_30s_detection_matches_rmst(self) -> None:
        b, _, _ = _session()
        r = correction_velocity(b.events, _CW2, seed="s")
        assert r.value == pytest.approx(1 - 30 / 600, abs=1e-4)
        assert r.details["median_detected_latency_sec"] == 30.0

    def test_missed_fault_lowers_velocity_instead_of_being_ignored(self) -> None:
        """v1 ignored uncaught errors; survival analysis counts them as censored."""
        caught_all, _, _ = _session()
        missed_one, _, _ = _session(catch=(True, True, False))
        v_all = correction_velocity(caught_all.events, _CW2).value
        v_missed = correction_velocity(missed_one.events, _CW2).value
        assert v_missed < v_all  # type: ignore[operator]

    def test_script_without_delivered_faults_is_insufficient(self) -> None:
        b = SessionBuilder()
        b.response(10)
        b.end(100)
        assert correction_velocity(b.events, _CW2).status == "insufficient_evidence"


class TestKaplanMeier:
    @pytest.mark.parametrize(
        ("durations", "observed", "expected"),
        [
            ([0, 0, 0], [True] * 3, 0.0),
            ([900, 900], [False, False], 600.0),
            ([60], [True], 60.0),
            ([60, 120], [True, True], 90.0),
            ([60, 30], [True, False], 60.0),
            ([100, 100], [True, False], 350.0),
        ],
    )
    def test_rmst_hand_computed(
        self, durations: list[float], observed: list[bool], expected: float
    ) -> None:
        assert kaplan_meier_rmst(durations, observed, 600.0) == pytest.approx(expected)
