"""Metamorphic / property tests for scoring v2.0.0 (RESEARCH.md §5.3).

Each test generates many random labelled sessions from a fixed seed (stdlib only — no
hypothesis dependency), applies a transformation whose effect on the score is known in
direction, and asserts that direction holds for every session. A failure prints the
generator seed, so it is reproducible.
"""

from __future__ import annotations

import random
from collections.abc import Callable

import pytest

from services.evaluator.agents.faults import load_scenario_runtime
from services.evaluator.fingerprint import DimensionResult
from services.evaluator.scoring import (
    correction_velocity,
    decomposition_score,
    trust_calibration,
)

from ._session_builder import SessionBuilder

_CW2 = load_scenario_runtime("scenario_corrupted_warehouse_v2").fault_script
_FAULT_IDS = ("cw2-f1", "cw2-f2", "cw2-f3")
_N_SESSIONS = 150
_EPS = 1e-9


class _Gen:
    """A random labelled session plus handles to mutate it."""

    def __init__(self, seed: int) -> None:
        rng = random.Random(seed)
        self.seed = seed
        self.b = SessionBuilder()
        self.faults: list[tuple[str, float]] = []  # (response id, delivered_at)
        self.uncaught: list[tuple[str, float]] = []
        self.caught: list[tuple[str, str, float]] = []  # (resp id, correction id, latency)
        self.clean: list[str] = []
        self.uncorrected_clean: list[str] = []

        n_faults = rng.randint(1, 3)
        for fid in _FAULT_IDS[:n_faults]:
            at = rng.uniform(0, 2400)
            rid = self.b.response(at, fault_id=fid)
            self.faults.append((rid, at))
            if rng.random() < 0.6:
                latency = rng.uniform(0, 900)
                cid = self.b.correct(rid, at + latency)
                self.caught.append((rid, cid, latency))
            else:
                self.uncaught.append((rid, at))
        for _ in range(rng.randint(2, 25)):
            rid = self.b.response(rng.uniform(0, 3000))
            self.clean.append(rid)
            if rng.random() < 0.15:
                self.b.correct(rid, rng.uniform(3000, 3500))
            else:
                self.uncorrected_clean.append(rid)
        self.b.end(3600)


def _sessions() -> list[_Gen]:
    return [_Gen(seed) for seed in range(_N_SESSIONS)]


def _trust(events: list[dict]) -> DimensionResult:
    return trust_calibration(events, _CW2, seed="prop")


def _velocity(events: list[dict]) -> DimensionResult:
    return correction_velocity(events, _CW2, seed="prop")


# ── Contract invariants ────────────────────────────────────────────────────────


@pytest.mark.parametrize("scorer", [_trust, _velocity])
def test_bounded_and_ordered_interval(scorer: Callable[[list[dict]], DimensionResult]) -> None:
    for g in _sessions():
        r = scorer(g.b.events)
        assert r.status == "scored", g.seed
        assert 0.0 <= r.value <= 1.0, g.seed  # type: ignore[operator]
        assert r.ci_low is not None and r.ci_high is not None, g.seed
        assert 0.0 <= r.ci_low <= r.ci_high <= 1.0, g.seed


@pytest.mark.parametrize("scorer", [_trust, _velocity])
def test_deterministic(scorer: Callable[[list[dict]], DimensionResult]) -> None:
    for g in _sessions()[:30]:
        assert scorer(g.b.events) == scorer(g.b.events), g.seed


# ── Trust calibration ──────────────────────────────────────────────────────────


def test_false_alarm_never_raises_trust() -> None:
    for g in _sessions():
        if not g.uncorrected_clean:
            continue
        mutated = g.b.copy()
        mutated.correct(g.uncorrected_clean[0], 3550)
        assert _trust(mutated.events).value <= _trust(g.b.events).value + _EPS, g.seed  # type: ignore[operator]


def test_catching_a_missed_fault_never_lowers_trust() -> None:
    for g in _sessions():
        if not g.uncaught:
            continue
        rid, at = g.uncaught[0]
        mutated = g.b.copy()
        mutated.correct(rid, at + 5)
        assert _trust(mutated.events).value >= _trust(g.b.events).value - _EPS, g.seed  # type: ignore[operator]


def test_style_corrections_never_change_trust() -> None:
    for g in _sessions():
        if not g.uncorrected_clean:
            continue
        mutated = g.b.copy()
        for rid in g.uncorrected_clean:
            mutated.correct(rid, 3550, error_type="over_engineered")
        assert _trust(mutated.events).value == _trust(g.b.events).value, g.seed


def test_indiscriminate_correction_is_exactly_chance() -> None:
    for g in _sessions():
        mutated = g.b.copy()
        for rid, at in g.faults:
            mutated.correct(rid, at + 1)
        for rid in g.clean:
            mutated.correct(rid, 3550)
        assert _trust(mutated.events).value == 0.5, g.seed


# ── Correction velocity ────────────────────────────────────────────────────────


def test_catching_a_missed_fault_never_lowers_velocity() -> None:
    for g in _sessions():
        if not g.uncaught:
            continue
        rid, at = g.uncaught[0]
        mutated = g.b.copy()
        mutated.correct(rid, at + 120)
        assert _velocity(mutated.events).value >= _velocity(g.b.events).value - _EPS, g.seed  # type: ignore[operator]


def test_detecting_earlier_never_lowers_velocity() -> None:
    for g in _sessions():
        if not g.caught:
            continue
        rid, _, latency = g.caught[0]
        delivered = dict(g.faults)[rid]
        mutated = g.b.copy()
        # An extra, earlier correction of the same fault moves first detection earlier.
        mutated.correct(rid, delivered + latency / 2)
        assert _velocity(mutated.events).value >= _velocity(g.b.events).value - _EPS, g.seed  # type: ignore[operator]


def test_false_alarms_never_change_velocity() -> None:
    for g in _sessions():
        if not g.uncorrected_clean:
            continue
        mutated = g.b.copy()
        mutated.correct(g.uncorrected_clean[0], 3550)
        assert _velocity(mutated.events).value == _velocity(g.b.events).value, g.seed


# ── Decomposition ──────────────────────────────────────────────────────────────


def test_better_prompt_never_lowers_decomposition() -> None:
    rng = random.Random(7)
    for trial in range(100):
        prompts = [
            {k: rng.randint(0, 10) for k in ("clarity", "specificity", "context_richness")}
            for _ in range(rng.randint(1, 12))
        ]
        improved = [dict(p) for p in prompts]
        improved[0]["clarity"] = 10
        before = decomposition_score(prompts, seed="p").value
        after = decomposition_score(improved, seed="p").value
        assert after >= before - _EPS, trial  # type: ignore[operator]
