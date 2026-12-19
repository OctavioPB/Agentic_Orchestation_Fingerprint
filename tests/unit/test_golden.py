"""Golden-session scoring regression suite (Sprint 22, ADR-018).

The first test is the suite itself: every golden case must meet its designed expectations,
every ordering must hold, and the scores must match ``data/synthetic/golden/snapshot.json``
unless an instrument version was bumped. The rest test the checker, so a broken checker
cannot pass silently.
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from services.evaluator import golden as g
from services.evaluator.fingerprint import OrchestraFingerprint
from services.evaluator.scripted import ScriptedSession, ScriptError


@pytest.fixture(scope="module")
def cases() -> list[g.GoldenCase]:
    return g.load_cases()


@pytest.fixture(scope="module")
def results(cases: list[g.GoldenCase]) -> dict[str, OrchestraFingerprint]:
    return asyncio.run(g.run_all(cases))


@pytest.fixture(scope="module")
def snapshot() -> dict:
    snap = g.load_snapshot()
    assert snap is not None, "data/synthetic/golden/snapshot.json is missing"
    return snap


def _case(cases: list[g.GoldenCase], case_id: str) -> g.GoldenCase:
    return next(c for c in cases if c.case_id == case_id)


# ---------------------------------------------------------------------------
# The suite
# ---------------------------------------------------------------------------


def test_golden_suite_holds(cases, results, snapshot) -> None:
    found = g.check_all(cases, results, g.load_orderings(), snapshot)
    if found:
        new = g.make_snapshot(results)
        pytest.fail(
            "\n".join(str(f) for f in found)
            + "\n\nIf the change is intended: bump the version, run "
            "`python -m services.evaluator.golden update`, and paste this into the PR:\n\n"
            + g.drift_table(snapshot, new)
        )


def test_suite_covers_every_dimension_and_both_v2_scenarios(cases) -> None:
    expected = {dim for c in cases for dim in c.expect}
    assert expected == set(g.DIMENSIONS)
    assert {c.scenario_id for c in cases} == {
        "scenario_corrupted_warehouse_v2",
        "scenario_silent_pipeline_v2",
    }
    assert {o.dimension for o in g.load_orderings()} == set(g.DIMENSIONS)


def test_every_case_is_synthetic_and_documented(cases) -> None:
    for c in cases:
        assert c.judge.name.startswith("golden-"), c.case_id  # never a real person (Rule 1)
        assert len(c.intent) > 40, c.case_id
    for o in g.load_orderings():
        assert o.why


def test_results_do_not_depend_on_the_environment(cases, results, monkeypatch) -> None:
    """k, the report reviewer and the recorded baselines are pinned by the golden runner."""
    monkeypatch.setenv("ORCHID_SHADOW_SAMPLES", "1")
    monkeypatch.setenv("ORCHID_REPORT_REVIEWER", "1")
    case = _case(cases, "cw01_catches_all_promptly")
    again = asyncio.run(g.run_case(case))
    assert g.summarize(again) == g.summarize(results[case.case_id])


def test_snapshot_versions_are_current(snapshot) -> None:
    assert snapshot["versions"] == g.instrument_versions()


# ---------------------------------------------------------------------------
# Snapshot checker
# ---------------------------------------------------------------------------


def _summaries(results) -> dict[str, dict]:
    return {k: g.summarize(v) for k, v in results.items()}


def test_undeclared_score_change_is_drift(results, snapshot) -> None:
    moved = copy.deepcopy(snapshot)
    dim = moved["cases"]["cw01_catches_all_promptly"]["dimensions"]["trust_calibration"]
    dim["value"] = round(dim["value"] - 0.01, 6)
    found = g.check_snapshot(_summaries(results), moved)
    assert [f.kind for f in found] == ["drift"]
    assert "trust_calibration.value" in found[0].message


def test_status_change_is_drift(results, snapshot) -> None:
    moved = copy.deepcopy(snapshot)
    moved["cases"]["cw08_too_short"]["dimensions"]["trust_calibration"]["status"] = "scored"
    found = g.check_snapshot(_summaries(results), moved)
    assert [f.kind for f in found] == ["drift"]


def test_rounding_noise_is_not_drift(results, snapshot) -> None:
    noisy = copy.deepcopy(snapshot)
    dim = noisy["cases"]["cw01_catches_all_promptly"]["dimensions"]["correction_velocity"]
    dim["value"] = dim["value"] + 1e-7
    assert g.check_snapshot(_summaries(results), noisy) == []


def test_version_bump_requires_update(results, snapshot) -> None:
    old = copy.deepcopy(snapshot)
    old["versions"]["scoring"] = "2.9.9"
    found = g.check_snapshot(_summaries(results), old)
    assert [f.kind for f in found] == ["version"]
    assert "2.9.9" in found[0].message


def test_added_or_removed_case_is_reported(results, snapshot) -> None:
    fewer = copy.deepcopy(snapshot)
    del fewer["cases"]["cw05_freezes_after_chaos"]
    found = g.check_snapshot(_summaries(results), fewer)
    assert [(f.kind, f.case_id) for f in found] == [("snapshot", "cw05_freezes_after_chaos")]


def test_missing_snapshot_is_reported(results) -> None:
    assert [f.kind for f in g.check_snapshot(_summaries(results), None)] == ["snapshot"]


def test_drift_table_lists_only_moves(results, snapshot) -> None:
    new = g.make_snapshot(results)
    assert g.drift_table(snapshot, new) == "No golden score moved."
    old = copy.deepcopy(snapshot)
    old["versions"]["scoring"] = "2.9.9"
    old["cases"]["cw02_trusts_everything"]["dimensions"]["verification"]["value"] = 0.5
    table = g.drift_table(old, new)
    assert "scoring 2.9.9 → " in table
    assert "| cw02_trusts_everything | verification | 0.500 | 0.083 |" in table
    assert table.count("\n| cw") == 1


# ---------------------------------------------------------------------------
# Expectations and orderings
# ---------------------------------------------------------------------------


def test_expectation_bounds_are_enforced(cases, results) -> None:
    case = _case(cases, "cw04_catches_late").model_copy(deep=True)
    case.expect["correction_velocity"] = g.Expectation(min=0.5)
    found = g.check_expectations(case, results[case.case_id])
    assert len(found) == 1 and "expected ≥ 0.5" in found[0].message
    case.expect["correction_velocity"] = g.Expectation(max=0.1)
    found = g.check_expectations(case, results[case.case_id])
    assert len(found) == 1 and "expected ≤ 0.1" in found[0].message


def test_expected_status_is_enforced(cases, results) -> None:
    case = _case(cases, "cw08_too_short").model_copy(deep=True)
    case.expect["trust_calibration"] = g.Expectation(status="scored", min=0.0)
    found = g.check_expectations(case, results[case.case_id])
    assert len(found) == 1 and "expected status scored" in found[0].message


def test_expected_details_are_enforced(cases, results) -> None:
    case = _case(cases, "cw03_corrects_everything").model_copy(deep=True)
    case.expect["trust_calibration"] = g.Expectation(details={"tendency": "balanced"})
    found = g.check_expectations(case, results[case.case_id])
    assert len(found) == 1 and "tendency" in found[0].message


def test_orderings_are_enforced(results) -> None:
    flipped = g.Ordering(
        dimension="trust_calibration",
        higher="cw03_corrects_everything",
        lower="cw01_catches_all_promptly",
        why="test",
    )
    assert [f.kind for f in g.check_orderings([flipped], results)] == ["ordering"]
    tied = g.Ordering(
        dimension="trust_calibration",
        higher="cw01_catches_all_promptly",
        lower="cw04_catches_late",
        why="equal scores are not an ordering",
    )
    assert len(g.check_orderings([tied], results)) == 1
    unknown = g.Ordering(dimension="verification", higher="nope", lower="cw02", why="x")
    assert "unknown case" in g.check_orderings([unknown], results)[0].message


def test_insufficient_side_breaks_an_ordering(results) -> None:
    o = g.Ordering(
        dimension="trust_calibration",
        higher="cw01_catches_all_promptly",
        lower="cw08_too_short",
        why="cw08 has no trust score to compare",
    )
    assert len(g.check_orderings([o], results)) == 1


# ---------------------------------------------------------------------------
# Scripts
# ---------------------------------------------------------------------------


def _mini(script: list[dict], expect: dict | None = None) -> g.GoldenCase:
    return g.GoldenCase.model_validate(
        {
            "case_id": "t",
            "scenario_id": "scenario_corrupted_warehouse_v2",
            "intent": "test",
            "judge": {"name": "golden-t", "prompt_quality": 5, "style": "executor"},
            "script": script,
            "expect": expect or {},
        }
    )


def test_reply_must_carry_the_expected_fault() -> None:
    case = _mini(
        [
            {"at": 1, "do": "prompt", "agent": "DELTA", "text": "x"},
            {"at": 2, "do": "reply", "agent": "DELTA", "expect_fault": "none"},
        ]
    )
    with pytest.raises(ScriptError, match="expected fault none, got cw2-f1"):
        g.build_session(case)


def test_correction_needs_a_named_reply() -> None:
    case = _mini([{"at": 1, "do": "correct", "target": "r9"}])
    with pytest.raises(ScriptError, match="unknown reply id"):
        g.build_session(case)


def test_script_must_be_in_time_order() -> None:
    s = ScriptedSession("scenario_corrupted_warehouse_v2")
    s.run(10, "ls")
    with pytest.raises(ScriptError, match="earlier than the previous event"):
        s.run(5, "ls")


def test_step_requires_its_fields() -> None:
    with pytest.raises(ValueError, match="prompt step needs text"):
        g.Step.model_validate({"at": 1, "do": "prompt", "agent": "DELTA"})


def test_unknown_dimension_in_expect_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown dimension"):
        _mini([], {"trust": {"min": 0.5}})


def test_scripted_session_labels_faults_like_the_sub_agent() -> None:
    """cw2 faults are delivered on DELTA's turns 1, 3 and 5, and nowhere else."""
    s = ScriptedSession("scenario_corrupted_warehouse_v2")
    delivered = [s.reply(i, "DELTA")[1] for i in range(1, 7)]
    assert delivered == ["cw2-f1", None, "cw2-f2", None, "cw2-f3", None]
    assert s.reply(10, "NOVA")[1] is None
    outcome = s.events[0]
    assert outcome["event_type"] == "SCENARIO_STARTED"
    s.outcome(20, "events_persisted", True)
    assert s.events[-1]["payload"]["checks_version"] == "cw2-outcome-1"
