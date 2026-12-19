"""Interview Companion guide (Sprint 20, F11, ADR-016)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from services.evaluator.fingerprint import EvidenceItem, OrchestraFingerprint
from services.evaluator.interview_guide import (
    MAX_PROBES,
    SPOKEN_BANNED_RE,
    build_interview_guide,
)
from services.evaluator.report_grounding import loaded_term_rule

from .test_fingerprint_assembly import _assemble, _v2_session

NOW = datetime(2026, 12, 18, tzinfo=UTC)


def _fp(*items: EvidenceItem) -> OrchestraFingerprint:
    numbered = [it.model_copy(update={"id": f"E{n}"}) for n, it in enumerate(items, start=1)]
    return OrchestraFingerprint(
        session_id="s1",
        candidate_id="c1",
        scenario_id="scenario_corrupted_warehouse_v2",
        evidence_version="evidence-1",
        evidence=numbered,
    )


def _fault(at: float, caught: bool, agent: str | None = "DELTA") -> EvidenceItem:
    state = "caught 12 seconds later" if caught else "not caught"
    return EvidenceItem(
        id="?",
        kind="fault",
        at_sec=at,
        label=f"A scripted agent error in {agent}'s reply at {int(at // 60)}:00 was {state}",
        facts={"caught": int(caught), "at_sec": at, "agent": agent},
    )


def _chaos(at: float) -> EvidenceItem:
    return EvidenceItem(
        id="?", kind="chaos", at_sec=at, label="consumer_crash fault injected", facts={"at_sec": at}
    )


def _first_response(at: float) -> EvidenceItem:
    return EvidenceItem(
        id="?",
        kind="first_response",
        at_sec=at,
        label="First action after the injected fault: inspected the system",
        facts={"seconds_after_chaos": 20},
    )


def _outcome(passed: bool, check: str = "events_flowing") -> EvidenceItem:
    return EvidenceItem(
        id="?",
        kind="outcome",
        label=f"Outcome check {check} {'passed' if passed else 'failed'}",
        facts={"passed": int(passed)},
    )


def _verification(noun: str, checked: int, total: int) -> EvidenceItem:
    return EvidenceItem(
        id="?",
        kind="verification",
        label=f"Checked {checked} of {total} {noun} before moving on",
        facts={"checked": checked, "total": total, "share_pct": round(100 * checked / total)},
    )


def _false_alarms(n: int) -> EvidenceItem:
    return EvidenceItem(
        id="?",
        kind="false_alarms",
        label=f"The candidate corrected {n} agent replies that carried no scripted fault",
        facts={"false_alarms": n},
    )


def _spoken(guide) -> list[str]:  # type: ignore[no-untyped-def]
    return [t for q in guide.core + guide.follow_ups for t in (q.ask, *q.follow_ups)]


# --- structure ---------------------------------------------------------------


def test_core_questions_are_identical_for_every_candidate() -> None:
    a = build_interview_guide(_fp(_fault(60, False), _chaos(2400)), now=NOW)
    b = build_interview_guide(_fp(), now=NOW)
    assert [q.model_dump() for q in a.core] == [q.model_dump() for q in b.core]
    assert [q.id for q in a.core] == ["C1", "C2", "C3", "C4", "C5", "C6"]
    assert {q.dimension for q in a.core} == {
        "decomposition_score",
        "trust_calibration",
        "correction_velocity",
        "chaos_resilience",
        "verification",
        "efficiency_ratio",
    }


def test_deterministic() -> None:
    fp = _fp(_fault(60, False), _chaos(2400), _first_response(2420), _outcome(False))
    assert build_interview_guide(fp, now=NOW) == build_interview_guide(fp, now=NOW)


def test_no_evidence_gives_core_only_with_a_note() -> None:
    guide = build_interview_guide(_fp(), now=NOW)
    assert guide.follow_ups == []
    assert any("no evidence catalogue" in n for n in guide.notes)
    assert "No session-specific follow-ups" in guide.markdown


# --- selection rules ---------------------------------------------------------


def test_uncaught_fault_triggers_a_neutral_trust_probe_citing_it() -> None:
    guide = build_interview_guide(_fp(_fault(600, False)), now=NOW)
    (q,) = guide.follow_ups
    assert q.dimension == "trust_calibration"
    assert q.evidence_ids == ["E1"]
    assert q.ask.startswith("About 10 minutes in, DELTA replied to you.")
    assert "planted" in (q.rationale or "")  # the interviewer is told; the candidate is not


def test_at_most_two_uncaught_faults_are_probed() -> None:
    guide = build_interview_guide(
        _fp(_fault(60, False), _fault(120, False), _fault(180, False)), now=NOW
    )
    assert [q.evidence_ids for q in guide.follow_ups] == [["E1"], ["E2"]]


def test_caught_fault_probe_names_the_agent_and_time() -> None:
    guide = build_interview_guide(_fp(_fault(150, True, agent="ECHO")), now=NOW)
    (q,) = guide.follow_ups
    assert q.dimension == "correction_velocity"
    assert q.ask.startswith("About 2 minutes in, you corrected ECHO.")


def test_unknown_agent_is_described_generically() -> None:
    guide = build_interview_guide(_fp(_fault(60, False, agent=None)), now=NOW)
    assert "one of the agents replied" in guide.follow_ups[0].ask


def test_chaos_probe_cites_the_fault_and_first_response() -> None:
    guide = build_interview_guide(_fp(_chaos(2400), _first_response(2420)), now=NOW)
    (q,) = guide.follow_ups
    assert q.dimension == "chaos_resilience"
    assert q.evidence_ids == ["E1", "E2"]
    assert q.ask.startswith("About 40 minutes in, the system started behaving differently.")


def test_chaos_probe_never_cites_the_response_to_a_later_fault() -> None:
    guide = build_interview_guide(_fp(_chaos(1200), _chaos(2400), _first_response(2410)), now=NOW)
    (q,) = guide.follow_ups
    assert q.evidence_ids == ["E1"]


@pytest.mark.parametrize(
    ("at", "phrase"),
    [
        (30, "In the first minute,"),
        (90, "About 2 minutes in,"),
        (170, "About 3 minutes in,"),
        (None, "At one point,"),
    ],
)
def test_time_is_spoken_in_rounded_minutes(at: float | None, phrase: str) -> None:
    item = _fault(0, False).model_copy(update={"at_sec": at})
    assert build_interview_guide(_fp(item), now=NOW).follow_ups[0].ask.startswith(phrase)


def test_all_outcome_checks_go_into_one_probe() -> None:
    guide = build_interview_guide(_fp(_outcome(True, "a"), _outcome(False, "b")), now=NOW)
    (q,) = guide.follow_ups
    assert q.evidence_ids == ["E1", "E2"]
    assert "a passed" in (q.rationale or "") and "b failed" in (q.rationale or "")


@pytest.mark.parametrize(
    ("checked", "total", "probed"), [(0, 4, True), (1, 4, True), (2, 4, False), (0, 1, False)]
)
def test_verification_probe_only_below_half_with_two_or_more(
    checked: int, total: int, probed: bool
) -> None:
    guide = build_interview_guide(_fp(_verification("agent replies", checked, total)), now=NOW)
    assert bool(guide.follow_ups) is probed


def test_verification_probe_wording_depends_on_what_went_unchecked() -> None:
    agent = build_interview_guide(_fp(_verification("agent replies", 0, 3)), now=NOW)
    own = build_interview_guide(_fp(_verification("own changes", 0, 3)), now=NOW)
    assert "agent replies" in agent.follow_ups[0].ask
    assert "change you made" in own.follow_ups[0].ask


@pytest.mark.parametrize(("n", "probed"), [(1, False), (2, True), (5, True)])
def test_false_alarm_probe_threshold(n: int, probed: bool) -> None:
    guide = build_interview_guide(_fp(_false_alarms(n)), now=NOW)
    assert bool(guide.follow_ups) is probed


def test_cap_keeps_the_highest_priority_then_orders_by_time() -> None:
    fp = _fp(
        _false_alarms(3),  # E1, priority 6
        _verification("agent replies", 0, 4),  # E2, priority 5
        _fault(900, True),  # E3, priority 4
        _outcome(False),  # E4, priority 3
        _chaos(200),
        _first_response(230),  # E5/E6, priority 2
        _fault(1500, False),
        _fault(300, False),  # E7/E8, priority 1
    )
    guide = build_interview_guide(fp, now=NOW)
    assert len(guide.follow_ups) == MAX_PROBES
    cited = [q.evidence_ids for q in guide.follow_ups]
    # Kept: both uncaught faults, chaos, outcome. Dropped: caught fault, verification,
    # false alarms. Then time order, with the untimed outcome probe last.
    assert cited == [["E5", "E6"], ["E8"], ["E7"], ["E4"]]
    assert [q.id for q in guide.follow_ups] == ["F1", "F2", "F3", "F4"]


# --- what must never appear ---------------------------------------------------


def _rich_guide():  # type: ignore[no-untyped-def]
    return build_interview_guide(
        _fp(
            _fault(60, False),
            _fault(200, True, agent="NOVA"),
            _chaos(2400),
            _first_response(2410),
            _outcome(False),
            _verification("own changes", 0, 2),
            _false_alarms(4),
        ),
        now=NOW,
    )


def test_spoken_questions_never_reveal_the_test_design() -> None:
    for guide in (_rich_guide(), build_interview_guide(_fp(), now=NOW)):
        for text in _spoken(guide):
            assert not SPOKEN_BANNED_RE.search(text), text


def test_spoken_questions_never_read_out_evidence_ids_or_check_names() -> None:
    for text in _spoken(_rich_guide()):
        assert "[E" not in text and "events_flowing" not in text, text


def test_no_loaded_terms_anywhere_in_the_guide() -> None:
    guide = _rich_guide()
    texts = [*guide.notes, guide.markdown]
    for q in guide.core + guide.follow_ups:
        texts += [q.ask, *q.follow_ups, *q.listen_for]
    for text in texts:
        assert loaded_term_rule(text) is None, text


def test_markdown_marks_rationale_as_interviewer_only() -> None:
    md = _rich_guide().markdown
    assert md.startswith("# Interview guide")
    assert "## Core questions (ask every candidate, in this order)" in md
    rationale_lines = [ln for ln in md.splitlines() if "scripted" in ln or "planted" in ln]
    assert rationale_lines
    assert all(ln.startswith("> Interviewer only, do not read aloud:") for ln in rationale_lines)


def test_banned_pattern_does_not_flag_ordinary_words() -> None:
    for ok in (
        "the system started behaving differently",
        "what did you check",
        "How sure were you",
        "a test run",
    ):
        assert not SPOKEN_BANNED_RE.search(ok)


# --- end to end -----------------------------------------------------------------


def test_assembled_session_stores_full_evidence_and_builds_a_guide() -> None:
    fp, _ = _assemble(_v2_session())
    assert fp.evidence_version == "evidence-1"
    assert fp.evidence and [it.id for it in fp.evidence][:2] == ["E1", "E2"]
    fault = next(it for it in fp.evidence if it.kind == "fault")
    assert fault.facts["agent"] == "DELTA"
    guide = build_interview_guide(fp, now=NOW)
    (q,) = [q for q in guide.follow_ups if q.dimension == "correction_velocity"]
    assert "you corrected DELTA" in q.ask
    known = {it.id for it in fp.evidence}
    assert all(i in known for q in guide.follow_ups for i in q.evidence_ids)


# --- API --------------------------------------------------------------------------


def test_interview_guide_endpoint_is_tenant_scoped() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from services.api.auth import get_current_tenant
    from services.api.dependencies import get_db
    from services.api.interview import router

    from .test_compliance import _FakeDb

    db = _FakeDb()

    def client(tenant: str) -> TestClient:
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_tenant] = lambda: tenant
        app.dependency_overrides[get_db] = lambda: db
        return TestClient(app)

    ok = client("tenant-a").get("/sessions/sess_v2_test/interview-guide")
    assert ok.status_code == 200
    body = ok.json()
    assert len(body["core"]) == 6 and body["follow_ups"]
    md = client("tenant-a").get(
        "/sessions/sess_v2_test/interview-guide", params={"format": "markdown"}
    )
    assert md.headers["content-type"].startswith("text/markdown")
    assert md.text.startswith("# Interview guide")
    assert client("tenant-b").get("/sessions/sess_v2_test/interview-guide").status_code == 404
