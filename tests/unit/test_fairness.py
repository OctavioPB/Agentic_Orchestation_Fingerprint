"""Fairness and drift statistics (Sprint 15, ADR-010)."""

from __future__ import annotations

import math
import random
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from services.evaluator.baseline import AiSoloRun
from services.evaluator.fairness import (
    AuditRecord,
    baseline_stats,
    chi2_1df_p,
    dif_analysis,
    distribution_stats,
    fairness_report,
    fisher_exact_two_sided,
    impact_table,
    katz_ratio_ci,
    mantel_haenszel_dif,
    score_drift,
)

_NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _rec(
    i: int,
    score: float | None,
    sex: str | None = None,
    race: str | None = None,
    faults: dict[str, bool] | None = None,
    days_ago: float = 60,
) -> AuditRecord:
    return AuditRecord(
        candidate_id=f"c{i:04d}",
        scores={"trust_calibration": score},
        sex=sex,
        race_ethnicity=race,
        fault_outcomes=faults or {},
        assembled_at=_NOW - timedelta(days=days_ago),
    )


# --- exact and asymptotic tests ------------------------------------------------------


def test_fisher_exact_matches_known_values() -> None:
    assert fisher_exact_two_sided(3, 1, 1, 3) == pytest.approx(0.4857, abs=1e-4)  # tea tasting
    assert fisher_exact_two_sided(1, 9, 11, 3) == pytest.approx(0.002759, abs=1e-5)
    assert fisher_exact_two_sided(5, 5, 5, 5) == pytest.approx(1.0)
    assert fisher_exact_two_sided(0, 0, 0, 0) == 1.0


def test_fisher_exact_is_symmetric() -> None:
    assert fisher_exact_two_sided(2, 8, 7, 3) == pytest.approx(fisher_exact_two_sided(7, 3, 2, 8))
    assert fisher_exact_two_sided(2, 8, 7, 3) == pytest.approx(fisher_exact_two_sided(2, 7, 8, 3))


def test_katz_interval_brackets_the_ratio_and_is_log_symmetric() -> None:
    lo, hi = katz_ratio_ci(20, 50, 30, 50)  # type: ignore[misc]
    rr = (20 / 50) / (30 / 50)
    assert lo < rr < hi
    assert math.log(rr) - math.log(lo) == pytest.approx(math.log(hi) - math.log(rr))
    assert katz_ratio_ci(0, 10, 5, 10) is not None  # zero cell handled
    assert katz_ratio_ci(1, 0, 5, 10) is None


def test_chi2_p_value() -> None:
    assert chi2_1df_p(3.841) == pytest.approx(0.05, abs=1e-3)
    assert chi2_1df_p(0.0) == 1.0


# --- impact ratios ----------------------------------------------------------------------


def _two_groups(n_f: int, above_f: int, n_m: int, above_m: int) -> list[AuditRecord]:
    """Scores 0.9 (above the median) or 0.1, with a balancing block at the median 0.5."""
    recs, i = [], 0
    for sex, n, above in (("female", n_f, above_f), ("male", n_m, above_m)):
        for k in range(n):
            recs.append(_rec(i, 0.9 if k < above else 0.1, sex=sex))
            i += 1
    return recs


def test_scoring_rate_impact_ratio_follows_ll144() -> None:
    recs = _two_groups(50, 15, 50, 30)
    t = impact_table(recs, "trust_calibration", "sex")
    rows = {r.category: r for r in t.rows}
    # Median of 45 x 0.9 and 55 x 0.1 is 0.1; "above the median" is strict.
    assert t.median == pytest.approx(0.1)
    assert rows["male"].role == "reference" and rows["male"].scoring_rate == 0.6
    assert rows["female"].scoring_rate == 0.3
    assert rows["female"].impact_ratio == pytest.approx(0.5)
    assert rows["female"].below_four_fifths
    assert rows["female"].fisher_p is not None and rows["female"].fisher_p < 0.01
    assert rows["female"].ratio_ci_low < 0.5 < rows["female"].ratio_ci_high  # type: ignore[operator]
    assert rows["male"].impact_ratio == 1.0 and not rows["male"].below_four_fifths


def test_unknown_candidates_are_counted_but_excluded_from_ratios() -> None:
    recs = _two_groups(40, 20, 40, 20) + [_rec(900 + k, 0.9) for k in range(10)]
    recs += [_rec(950, 0.9, sex="decline")]
    t = impact_table(recs, "trust_calibration", "sex")
    assert t.n_unknown == 11 and t.n_scored == 91
    assert sum(r.n for r in t.rows) == 80


def test_small_categories_are_listed_but_excluded() -> None:
    recs = _two_groups(60, 30, 60, 30) + [_rec(999, 0.9, sex="another")]  # 1/121 < 2%
    rows = {r.category: r for r in impact_table(recs, "trust_calibration", "sex").rows}
    assert rows["another"].role == "excluded_small" and rows["another"].impact_ratio is None


def test_small_groups_are_marked_unstable() -> None:
    rows = {
        r.category: r
        for r in impact_table(_two_groups(10, 3, 10, 6), "trust_calibration", "sex").rows
    }
    assert rows["female"].below_four_fifths and rows["female"].unstable
    big = {
        r.category: r
        for r in impact_table(_two_groups(400, 120, 400, 240), "trust_calibration", "sex").rows
    }
    assert big["female"].below_four_fifths and not big["female"].unstable


def test_intersectional_categories_need_both_answers() -> None:
    recs = [
        _rec(0, 0.9, "female", "asian"),
        _rec(1, 0.1, "female", None),
        _rec(2, 0.2, None, "asian"),
        _rec(3, 0.8, "male", "white"),
    ]
    t = impact_table(recs, "trust_calibration", "intersectional")
    assert {r.category for r in t.rows} == {"female | asian", "male | white"}
    assert t.n_unknown == 2


def test_null_scores_are_not_part_of_the_sample() -> None:
    recs = _two_groups(30, 15, 30, 15) + [_rec(800 + k, None, sex="female") for k in range(5)]
    assert impact_table(recs, "trust_calibration", "sex").n_scored == 60


def test_relabelling_categories_does_not_change_ratios() -> None:
    a = impact_table(_two_groups(50, 15, 50, 30), "trust_calibration", "sex")
    swapped = [
        _rec(i, r.scores["trust_calibration"], sex={"female": "male", "male": "female"}[r.sex])  # type: ignore[index]
        for i, r in enumerate(_two_groups(50, 15, 50, 30))
    ]
    b = impact_table(swapped, "trust_calibration", "sex")
    assert sorted(r.impact_ratio for r in a.rows) == sorted(r.impact_ratio for r in b.rows)  # type: ignore[type-var]


# --- DIF ------------------------------------------------------------------------------


def _dif_population(harder_for_female: bool, n: int = 200, seed: int = 7) -> list[AuditRecord]:
    rng = random.Random(seed)
    recs = []
    for i in range(n):
        sex = "female" if i % 2 else "male"
        skill = rng.random()
        faults = {f"f{k}": rng.random() < skill for k in (1, 2, 3)}
        p_item = skill * (0.25 if harder_for_female and sex == "female" else 1.0)
        faults["f4"] = rng.random() < p_item
        recs.append(_rec(i, skill, sex=sex, faults=faults))
    return recs


def test_mantel_haenszel_flags_a_fault_that_is_harder_for_one_group() -> None:
    d = mantel_haenszel_dif(_dif_population(True), "f4", "sex", "female", "male")
    assert d.status == "computed" and d.ets_class == "C"
    assert d.delta_mh is not None and d.delta_mh < -1.5  # harder for the focal group
    assert d.p_value is not None and d.p_value < 0.05


def test_no_dif_when_groups_are_exchangeable() -> None:
    results = [
        mantel_haenszel_dif(_dif_population(False, seed=s), "f4", "sex", "female", "male")
        for s in range(5)
    ]
    assert sum(r.ets_class == "C" for r in results) == 0


def test_dif_needs_enough_people_per_group() -> None:
    d = mantel_haenszel_dif(_dif_population(True, n=30), "f4", "sex", "female", "male")
    assert d.status == "insufficient_sample" and d.ets_class is None


def test_dif_analysis_compares_each_group_with_the_largest() -> None:
    results = dif_analysis(_dif_population(True, n=201))  # 101 male, 100 female
    assert {(r.focal, r.reference) for r in results} == {("female", "male")}
    assert {r.fault_id for r in results} == {"f1", "f2", "f3", "f4"}


# --- distribution, drift, baseline --------------------------------------------------------


def test_ceiling_effect_is_flagged() -> None:
    recs = [_rec(i, 1.0 if i < 30 else 0.5) for i in range(100)]
    d = distribution_stats(recs, "trust_calibration")
    assert d.flag == "ceiling" and d.ceiling_share == 0.3
    assert distribution_stats([], "trust_calibration").flag == "no_data"


def test_drift_needs_a_real_shift_and_enough_sessions() -> None:
    rng = random.Random(1)
    old = [_rec(i, rng.gauss(0.5, 0.1), days_ago=90) for i in range(40)]
    shifted = [_rec(100 + i, rng.gauss(0.8, 0.1), days_ago=5) for i in range(40)]
    same = [_rec(200 + i, rng.gauss(0.5, 0.1), days_ago=5) for i in range(40)]
    assert score_drift(old + shifted, "trust_calibration", _NOW).flagged
    assert not score_drift(old + same, "trust_calibration", _NOW).flagged
    assert not score_drift(old + shifted[:5], "trust_calibration", _NOW).flagged


def test_baseline_stats_group_by_model_and_prompt() -> None:
    runs = [
        AiSoloRun(
            run_id="a",
            model_id="gpt-4o",
            duration_sec=100,
            checks={"x": True, "y": False},
            prompt_version="ai-solo-v1",
        ),
        AiSoloRun(
            run_id="b",
            model_id="gpt-4o",
            duration_sec=300,
            checks={"x": True, "y": True},
            prompt_version="ai-solo-v1",
        ),
        AiSoloRun(run_id="c", model_id="gpt-5", duration_sec=50, checks={"x": True, "y": True}),
    ]
    stats = {s.model_id: s for s in baseline_stats(runs)}
    assert stats["gpt-4o"].n_runs == 2 and stats["gpt-4o"].mean_outcome_fraction == 0.75
    assert stats["gpt-4o"].median_duration_sec == 200
    assert stats["gpt-5"].prompt_version is None


# --- the report and isolation from scoring --------------------------------------------------


def test_report_is_exploratory_below_200_and_lists_flags() -> None:
    report = fairness_report(_two_groups(50, 15, 50, 30), tenant_id="t", scenario_id="s", now=_NOW)
    assert report.exploratory and report.n_candidates == 100 and report.n_self_identified == 100
    assert any("trust_calibration/sex/female" in f for f in report.flags)
    assert report.notes[0].startswith("Exploratory")
    assert len(report.impact) == 6 * 3


_SCORING_MODULES = [
    "services/evaluator/scoring.py",
    "services/evaluator/fingerprint_assembler.py",
    "services/evaluator/shadow_agent.py",
    "services/evaluator/process.py",
    "services/evaluator/outcome.py",
]


@pytest.mark.parametrize("module", _SCORING_MODULES)
def test_scoring_never_reads_demographics(module: str) -> None:
    src = (Path(__file__).parents[2] / module).read_text(encoding="utf-8")
    assert not re.search(r"fairness|self_id|race_ethnicity|compliance_repository", src)
