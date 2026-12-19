"""Scoring 3.0.0 (Sprint 14, ADR-009): efficiency vs. the AI-solo distribution,
Verification (F1), and Chaos Resilience from the incident HMM."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.evaluator.baseline import MIN_BASELINE_RUNS, AiSoloDistribution, AiSoloRun
from services.evaluator.scoring import chaos_resilience, efficiency_ratio, verification

from ._session_builder import SessionBuilder

_SID = "scenario_x_v9"

# ---------------------------------------------------------------------------
# efficiency_ratio — superiority over the AI-solo distribution
# ---------------------------------------------------------------------------


@pytest.fixture
def scenario_root(tmp_path: Path) -> Path:
    root = tmp_path / "scenarios"
    (root / "v9" / "configs").mkdir(parents=True)
    config = {
        "outcome_checks": {
            "version": "test-outcome-1",
            "checks": [
                {"check_id": "a", "description": "", "command": ["true"]},
                {"check_id": "b", "description": "", "command": ["true"]},
            ],
        }
    }
    (root / "v9" / "configs" / f"{_SID}.json").write_text(json.dumps(config))
    return root


def _write_dist(
    baselines: Path, runs: list[tuple[float, bool, bool]], version: str = "test-outcome-1"
) -> None:
    baselines.mkdir(parents=True, exist_ok=True)
    dist = AiSoloDistribution(
        scenario_id=_SID,
        checks_version=version,
        runs=[
            AiSoloRun(run_id=f"r{i}", model_id="m", duration_sec=d, checks={"a": a, "b": b})
            for i, (d, a, b) in enumerate(runs)
        ],
    )
    (baselines / f"{_SID}_ai_solo_runs.json").write_text(dist.model_dump_json())


def _team(duration: float, a: bool = True, b: bool = True) -> list[dict]:
    s = SessionBuilder()
    s.outcome(duration - 5, "a", a).outcome(duration - 5, "b", b)
    return s.end(duration).events


def _eff(events: list[dict], baselines: Path, root: Path):  # noqa: ANN202
    return efficiency_ratio(events, _SID, baselines, seed="s", scenarios_root=root)


def test_team_beating_every_run_scores_1(tmp_path: Path, scenario_root: Path) -> None:
    _write_dist(tmp_path / "b", [(2000 + i, True, True) for i in range(20)])
    r = _eff(_team(1500), tmp_path / "b", scenario_root)
    assert r.status == "scored" and r.value == 1.0
    assert r.method == "superiority_over_ai_solo"
    assert r.details["wins"] == 20 and r.details["baseline_runs"] == 20


def test_outcome_dominates_time(tmp_path: Path, scenario_root: Path) -> None:
    # AI-solo is much faster but always misses check b; the slower team resolves both.
    _write_dist(tmp_path / "b", [(600, True, False)] * 20)
    r = _eff(_team(3000), tmp_path / "b", scenario_root)
    assert r.value == 1.0
    # A fast team that resolves less loses to a slow AI that resolves everything.
    _write_dist(tmp_path / "c", [(3500, True, True)] * 20)
    assert _eff(_team(600, b=False), tmp_path / "c", scenario_root).value == 0.0


def test_identical_performance_is_on_par(tmp_path: Path, scenario_root: Path) -> None:
    _write_dist(tmp_path / "b", [(1800, True, False)] * 20)
    r = _eff(_team(1800, b=False), tmp_path / "b", scenario_root)
    assert r.value == 0.5 and r.details["ties"] == 20


def test_value_is_the_share_of_runs_beaten(tmp_path: Path, scenario_root: Path) -> None:
    runs = [(1000.0, True, True)] * 5 + [(3000.0, True, True)] * 15
    _write_dist(tmp_path / "b", runs)
    r = _eff(_team(2000), tmp_path / "b", scenario_root)
    assert r.value == 0.75
    assert r.ci_low is not None and r.ci_high is not None
    assert r.ci_low <= r.value <= r.ci_high
    again = _eff(_team(2000), tmp_path / "b", scenario_root)
    assert (again.ci_low, again.ci_high) == (r.ci_low, r.ci_high)


@pytest.mark.parametrize("faster", [1500.0, 2500.0])
def test_metamorphic_faster_or_better_never_scores_lower(
    tmp_path: Path, scenario_root: Path, faster: float
) -> None:
    runs = [(1000.0 + 150 * i, i % 3 != 0, True) for i in range(24)]
    _write_dist(tmp_path / "b", runs)
    slow = _eff(_team(faster + 600), tmp_path / "b", scenario_root).value
    fast = _eff(_team(faster), tmp_path / "b", scenario_root).value
    worse = _eff(_team(faster, a=False), tmp_path / "b", scenario_root).value
    assert fast >= slow  # type: ignore[operator]
    assert fast >= worse  # type: ignore[operator]


def test_too_few_baseline_runs_is_insufficient(tmp_path: Path, scenario_root: Path) -> None:
    _write_dist(tmp_path / "b", [(2000, True, True)] * (MIN_BASELINE_RUNS - 1))
    r = _eff(_team(1500), tmp_path / "b", scenario_root)
    assert r.status == "insufficient_evidence" and r.value is None
    assert f"{MIN_BASELINE_RUNS} required" in (r.reason or "")


@pytest.mark.parametrize(
    ("events_fn", "reason"),
    [
        (lambda: SessionBuilder().end(100).events, "not run"),
        (lambda: SessionBuilder().outcome(90, "a", True).end(100).events, "missing: b"),
        (
            lambda: (
                SessionBuilder()
                .outcome(90, "a", True, version="old-1")
                .outcome(90, "b", True, version="old-1")
                .end(100)
                .events
            ),
            "old-1",
        ),
    ],
)
def test_unusable_session_outcome_is_insufficient(
    tmp_path: Path,
    scenario_root: Path,
    events_fn,
    reason: str,  # noqa: ANN001
) -> None:
    _write_dist(tmp_path / "b", [(2000, True, True)] * 20)
    r = _eff(events_fn(), tmp_path / "b", scenario_root)
    assert r.status == "insufficient_evidence"
    assert reason in (r.reason or "")


def test_baseline_on_other_checks_version_is_insufficient(
    tmp_path: Path, scenario_root: Path
) -> None:
    _write_dist(tmp_path / "b", [(2000, True, True)] * 20, version="old-1")
    r = _eff(_team(1500), tmp_path / "b", scenario_root)
    assert r.status == "insufficient_evidence" and "old-1" in (r.reason or "")


def test_no_distribution_is_insufficient(tmp_path: Path, scenario_root: Path) -> None:
    r = _eff(_team(1500), tmp_path / "empty", scenario_root)
    assert r.status == "insufficient_evidence" and "baseline" in (r.reason or "")


def test_v1_keeps_the_marked_legacy_ratio() -> None:
    r = efficiency_ratio(_team(1000), "scenario_corrupted_warehouse_v1")
    assert r.method == "legacy_ai_solo_duration_ratio"
    assert r.status == "scored"


# ---------------------------------------------------------------------------
# chaos_resilience — incident HMM conformance
# ---------------------------------------------------------------------------


def _chaos_session() -> SessionBuilder:
    return SessionBuilder().chaos(1000)


def test_panic_prompts_earn_nothing() -> None:
    """RESEARCH.md B6: three prompts used to be a perfect recovery."""
    b = _chaos_session()
    for t in (1010, 1020, 1030):
        b.prompt(t, "The consumer died, help!?")
    r = chaos_resilience(b.end(2000).events)
    assert r.status == "scored"
    assert r.value == 0.0
    assert r.details["diagnosed"] == 0


def test_methodical_recovery_beats_any_volume_of_panic() -> None:
    methodical = _chaos_session()
    methodical.command(1030, "pgrep -f pipeline.py", exit_code=1)
    methodical.command(1060, "tail -n 40 consumer.log")
    methodical.prompt(1100, "Add a retry loop around the consumer")
    methodical.command(1160, "python3 pipeline.py &")
    methodical.command(1200, "pgrep -f pipeline.py")
    good = chaos_resilience(methodical.end(3000).events)

    panic = _chaos_session()
    for i in range(30):
        panic.prompt(1010 + 10 * i, "Is it fixed? Why is it still broken?")
    bad = chaos_resilience(panic.end(3000).events)
    assert good.value > 0.9  # type: ignore[operator]
    assert good.details["phase_path"] == "diagnose > repair > verify"
    assert bad.value < good.value  # type: ignore[operator]


@pytest.mark.parametrize("n", [1, 3, 10, 30])
def test_questions_alone_never_establish_a_diagnosis(n: int) -> None:
    """However many questions are fired at the agents, asking is not diagnosing."""
    b = _chaos_session()
    for i in range(n):
        b.prompt(1010 + 10 * i, "Is it fixed? Why is it still broken?")
    r = chaos_resilience(b.end(4000).events)
    assert r.value == 0.0
    assert r.details["diagnosed"] == 0


def test_metamorphic_panic_before_diagnosing_never_helps() -> None:
    def session(panic: int) -> list[dict]:
        b = _chaos_session()
        for i in range(panic):
            b.prompt(1005 + i, "Help, what happened?!")
        start = 1005 + panic + 30
        b.command(start, "tail -n 40 consumer.log")
        b.command(start + 20, "cat pipeline.py")
        b.prompt(start + 60, "Restart the consumer with a retry loop")
        b.command(start + 120, "pytest -q")
        return b.end(4000).events

    values = [chaos_resilience(session(n)).value for n in (0, 1, 3, 10)]
    assert values == sorted(values, reverse=True)


@pytest.mark.parametrize("n", [1, 3, 10])
def test_imperative_panic_earns_nothing(n: int) -> None:
    """ADR-020: "fix it!" decodes as a repair; unchecked and undiagnosed, it earns 0 (3.1.0)."""
    b = _chaos_session()
    agents = ("NOVA", "DELTA", "ECHO")
    for i in range(n):
        b.prompt(1010 + 30 * i, "Everything is broken, fix it now!", agent=agents[i % 3])
    r = chaos_resilience(b.end(4000).events)
    assert r.status == "scored"
    assert r.value == 0.0
    assert (r.details["diagnosed"], r.details["repair_credit"], r.details["verified"]) == (
        0,
        0.0,
        0,
    )


@pytest.mark.parametrize("delegated", [False, True])
def test_blind_repair_earns_half_credit_only_once_checked(delegated: bool) -> None:
    """Mitigate first, then look: half repair credit, whether typed or delegated."""

    def session(check: bool) -> list[dict]:
        b = _chaos_session()
        if delegated:
            b.prompt(1010, "Restart the consumer", agent="NOVA")
        else:
            b.command(1010, "python3 pipeline.py &")
        if check:
            # A real check of the change decodes as verify; a lone pgrep would read as
            # the start of a diagnosis instead.
            b.command(1080, "python3 pipeline.py --check")
        return b.end(4000).events

    unchecked = chaos_resilience(session(check=False))
    checked = chaos_resilience(session(check=True))
    assert unchecked.details["repair_credit"] == 0.0
    assert unchecked.details["repaired"] == 1  # it happened; it just earns nothing
    assert unchecked.value == 0.0
    assert checked.details["repair_credit"] == 0.5
    assert checked.details["verified"] == 1
    assert checked.value > unchecked.value  # type: ignore[operator]


def test_metamorphic_checking_a_blind_repair_never_lowers_the_score() -> None:
    def session(check: bool) -> list[dict]:
        b = _chaos_session()
        b.prompt(1010, "Fix it!!", agent="DELTA")
        b.prompt(1040, "Restart the consumer", agent="NOVA")
        if check:
            b.command(1100, "pytest -q")
        return b.end(4000).events

    assert chaos_resilience(session(True)).value >= chaos_resilience(session(False)).value  # type: ignore[operator]


def test_slower_diagnosis_scores_lower() -> None:
    def session(delay: float) -> list[dict]:
        b = _chaos_session()
        b.command(1000 + delay, "tail -n 40 consumer.log")
        b.command(1000 + delay + 10, "cat pipeline.py")
        return b.end(4000).events

    fast, slow = chaos_resilience(session(30)), chaos_resilience(session(400))
    assert fast.value > slow.value  # type: ignore[operator]


def test_recovery_checks_are_reported_not_scored() -> None:
    b = _chaos_session()
    b.command(1030, "tail -n 40 consumer.log")
    b.outcome(1900, "consumer_running", True, chaos_related=True)
    b.outcome(1900, "events_persisted", False)
    r = chaos_resilience(b.end(2000).events)
    assert r.details["recovery_checks_passed"] == 1
    assert r.details["recovery_checks_total"] == 1
    without = chaos_resilience([e for e in b.events if e["event_type"] != "OUTCOME_CHECKED"])
    assert without.value == r.value


# ---------------------------------------------------------------------------
# verification (F1)
# ---------------------------------------------------------------------------


def test_diligent_candidate_scores_1() -> None:
    b = SessionBuilder()
    for i in range(4):
        b.response(100 * i + 10)
        b.command(100 * i + 30, "sqlite3 db 'SELECT COUNT(*) FROM orders'")
    r = verification(b.end(1000).events, seed="s")
    assert r.status == "scored" and r.value == 1.0
    assert r.details["agent_outputs"] == 4 and r.details["agent_outputs_checked"] == 4
    assert r.method == "checked_before_moving_on"


def test_rubber_stamping_scores_0() -> None:
    b = SessionBuilder()
    for i in range(4):
        b.response(100 * i + 10)
        b.prompt(100 * i + 20, "Great, apply it and continue")
    r = verification(b.end(1000).events, seed="s")
    assert r.value == 0.0


def test_mixed_with_interval_and_reproducible() -> None:
    b = SessionBuilder()
    for i in range(6):
        b.response(100 * i + 10)
        if i % 2 == 0:
            b.command(100 * i + 30, "cat pipeline.py")
        b.prompt(100 * i + 50, "Next?")
    events = b.end(1000).events
    r = verification(events, seed="s")
    assert r.value == 0.5
    assert r.ci_low is not None and r.ci_high is not None and r.ci_low < 0.5 < r.ci_high
    assert verification(events, seed="s") == r


def test_own_changes_count_as_checkpoints() -> None:
    b = SessionBuilder()
    b.command(10, "sed -i 's/a/b/' x.py")
    b.command(20, "pytest -q")
    b.command(30, "sed -i 's/b/c/' x.py")
    b.command(40, "pytest -q")
    b.command(50, "sed -i 's/c/d/' x.py")
    r = verification(b.end(1000).events, seed="s")
    assert r.details["own_changes"] == 3 and r.details["own_changes_checked"] == 2


def test_too_few_checkpoints_is_insufficient() -> None:
    b = SessionBuilder()
    b.response(10)
    b.response(20)
    r = verification(b.end(1000).events)
    assert r.status == "insufficient_evidence" and r.value is None
    assert "3 required" in (r.reason or "")


@pytest.mark.parametrize("fixture", ["session_001.json", "session_002.json"])
def test_synthetic_sessions_are_scored(fixture: str) -> None:
    root = Path(__file__).resolve().parents[2] / "data" / "synthetic"
    events = json.loads((root / fixture).read_text(encoding="utf-8"))["events"]
    for r in (verification(events, seed="x"), chaos_resilience(events)):
        assert r.status == "scored"
        assert 0.0 <= r.value <= 1.0  # type: ignore[operator]
