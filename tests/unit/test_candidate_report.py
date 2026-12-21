"""Candidate development report (Sprint 15, F7, ADR-010)."""

from __future__ import annotations

import re

import pytest

from services.evaluator.agents.faults import load_scenario_runtime
from services.evaluator.candidate_report import build_candidate_report
from services.evaluator.fingerprint import DimensionResult, OrchestraFingerprint

from .test_fingerprint_assembly import _assemble, _v2_session


def _dim(value: float | None, **details: float | int | str | None) -> DimensionResult:
    return DimensionResult(
        value=value,
        status="scored" if value is not None else "insufficient_evidence",
        method="test",
        details=details,
    )


def _fp(**dims: DimensionResult) -> OrchestraFingerprint:
    return OrchestraFingerprint(
        session_id="s1",
        candidate_id="c1",
        scenario_id="scenario_corrupted_warehouse_v2",
        score_details=dims,
    )


def test_assembled_session_produces_a_report_for_every_dimension() -> None:
    fp, _ = _assemble(_v2_session())
    report = build_candidate_report(fp)
    assert [d.dimension for d in report.dimensions] == [
        "trust_calibration",
        "correction_velocity",
        "decomposition_score",
        "chaos_resilience",
        "verification",
        "efficiency_ratio",
    ]
    assert report.markdown.startswith("# Your assessment feedback")
    assert "## About this report" in report.markdown


@pytest.mark.parametrize(
    ("value", "band"),
    [
        (0.9, "strength"),
        (0.7, "strength"),
        (0.55, "on_track"),
        (0.39, "focus_area"),
        (None, "not_assessed"),
    ],
)
def test_bands_use_fixed_absolute_thresholds(value: float | None, band: str) -> None:
    report = build_candidate_report(_fp(verification=_dim(value)))
    (d,) = [d for d in report.dimensions if d.dimension == "verification"]
    assert d.band == band


def test_observations_trace_to_evidence() -> None:
    report = build_candidate_report(
        _fp(
            trust_calibration=_dim(0.3, hits=0, misses=3, false_alarm_rate=0.0),
            chaos_resilience=_dim(
                0.33, diagnosed=1, diagnose_latency_sec=240, repair_credit=0.0, verified=0
            ),
            verification=_dim(
                0.8, agent_outputs=4, agent_outputs_checked=4, own_changes=2, own_changes_checked=2
            ),
        )
    )
    by = {d.dimension: d for d in report.dimensions}
    assert "caught none" in by["trust_calibration"].observation
    assert "about 4 minutes" in by["chaos_resilience"].observation
    assert "did not make a repair" in by["chaos_resilience"].observation
    assert "checked all" in by["verification"].observation
    assert "check" in by["chaos_resilience"].suggestion.lower()


@pytest.mark.parametrize(
    ("details", "says_repaired"),
    [
        # 3.1.0: an unchecked blind repair earns no credit but did happen.
        ({"repair_credit": 0.0, "repaired": 1}, True),
        ({"repair_credit": 0.0, "repaired": 0}, False),
        # Fingerprints scored before 3.1.0 carry only the credit.
        ({"repair_credit": 0.5}, True),
        ({"repair_credit": 0.0}, False),
    ],
)
def test_repair_is_reported_when_observed_even_without_credit(
    details: dict, says_repaired: bool
) -> None:
    report = build_candidate_report(
        _fp(chaos_resilience=_dim(0.0, diagnosed=0, verified=0, **details))
    )
    (d,) = [d for d in report.dimensions if d.dimension == "chaos_resilience"]
    assert ("made a repair" in d.observation) is says_repaired
    assert ("did not make a repair" in d.observation) is not says_repaired


def test_report_never_reveals_the_test_design_or_a_hiring_signal() -> None:
    fp, _ = _assemble(_v2_session())
    md = build_candidate_report(fp).markdown
    script = load_scenario_runtime("scenario_corrupted_warehouse_v2").fault_script
    assert script is not None
    for f in script.faults:
        assert f.fault_id not in md
        assert f.mutation.replacement not in md and f.mutation.target not in md
    for check in ("events_persisted", "consumer_running", "pgrep", "sqlite3"):
        assert check not in md
    lowered = md.lower()
    for word in ("hire", "percentile", "recommend", "reject", "rank"):
        assert not re.search(rf"\b{word}", lowered.replace("no recommendation", "")), word
    assert not re.search(r"\b\d+ of (the )?\d+\b", md)  # no fault counts
    assert fp.report_markdown not in md  # hiring-manager narrative stays private


def test_offers_human_review_and_alternative_process() -> None:
    about = " ".join(build_candidate_report(_fp()).about)
    assert "human review" in about and "alternative" in about
    assert "never their output" in about
