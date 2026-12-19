"""Compliance Pack and compliance API (Sprint 15, F4/F7, ADR-010)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.api.auth import get_current_tenant
from services.api.compliance import router
from services.api.compliance_repository import audit_records_from_rows
from services.api.dependencies import get_db
from services.evaluator.compliance import DISCLAIMER, build_compliance_pack
from services.evaluator.fairness import AuditRecord, fairness_report
from services.evaluator.scoring import SCORING_VERSION

from .test_fingerprint_assembly import _assemble, _v2_session

_SID = "scenario_corrupted_warehouse_v2"
_T0 = datetime(2026, 11, 1, tzinfo=UTC)


def _records(n: int = 60) -> list[AuditRecord]:
    return [
        AuditRecord(
            candidate_id=f"c{i}",
            scores={"trust_calibration": 0.9 if i % 3 else 0.1, "verification": 0.5},
            sex="female" if i % 2 else "male",
            race_ethnicity="asian" if i % 4 else "white",
        )
        for i in range(n)
    ]


# --- the pack ---------------------------------------------------------------------------


def test_pack_without_a_fairness_report_still_documents_the_instrument() -> None:
    pack = build_compliance_pack("t1", _SID, None, ai_solo_runs=0)
    assert pack.bias_audit.status == "no_report"
    card = pack.model_card
    assert card.scoring_version == SCORING_VERSION
    assert (card.scenario_version, card.fault_script_version, card.outcome_checks_version) == (
        "v2",
        "cw2-faults-1",
        "cw2-outcome-1",
    )
    assert len(card.shadow_prompt_sha256) == 64
    assert set(card.dimensions) == {
        "efficiency_ratio",
        "trust_calibration",
        "correction_velocity",
        "decomposition_score",
        "chaos_resilience",
        "verification",
    }
    assert any("hiring decision" in x for x in card.does_not)
    assert any("cheating" in x.lower() for x in card.does_not)


def test_pack_markdown_has_every_section_and_the_disclaimer() -> None:
    report = fairness_report(_records(), tenant_id="t1", scenario_id=_SID)
    pack = build_compliance_pack("t1", _SID, report, ai_solo_runs=3)
    md = pack.markdown
    for heading in (
        "## 1. Bias audit data package",
        "## 2. Scoring model card",
        "## 3. EU AI Act technical documentation",
        "## 4. Candidate notice",
    ):
        assert heading in md
    assert DISCLAIMER in md and "independent auditor" in md
    assert "exploratory sample" in md
    assert pack.bias_audit.status == "available" and pack.bias_audit.n_candidates == 60
    assert pack.bias_audit.unknown_by_dimension["trust_calibration"] == 0
    assert {s.status for s in pack.annex_iv} == {"filled", "provider_input", "deployer_input"}


def test_candidate_notice_covers_the_required_elements() -> None:
    notice = build_compliance_pack("t1", _SID, None).candidate_notice_markdown
    for phrase in (
        "10 business days",
        "alternative selection process",
        "accommodation",
        "retention",
        "human review",
        "voluntary",
    ):
        assert phrase in notice, phrase


# --- repository --------------------------------------------------------------------------


def test_audit_records_keep_each_candidates_latest_fingerprint() -> None:
    prov = {"provenance": {"scoring_version": SCORING_VERSION}}
    fp_old = {"scores": {"verification": 0.1}, "fault_outcomes": [], **prov}
    fp_new = {
        "scores": {"verification": 0.9},
        "fault_outcomes": [{"fault_id": "cw2-f1", "caught": True}],
        "judge_reliability": {"band": "high"},
        **prov,
    }
    rows = [
        ("c1", json.dumps(fp_new), _T0 + timedelta(days=2), "female", "asian"),
        ("c1", json.dumps(fp_old), _T0, "female", "asian"),
        ("c2", json.dumps(fp_old), _T0, None, None),
    ]
    recs = {r.candidate_id: r for r in audit_records_from_rows(rows)}
    assert len(recs) == 2
    assert recs["c1"].scores["verification"] == 0.9
    assert recs["c1"].fault_outcomes == {"cw2-f1": True} and recs["c1"].judge_band == "high"
    assert recs["c2"].category("sex") is None


# --- API ---------------------------------------------------------------------------------


class _FakeDb:
    def __init__(self) -> None:
        self.candidates = {("tenant-a", "cand_1")}
        self.self_id: dict[tuple[str, str], tuple[str | None, str | None]] = {}
        self.reports: list[tuple[str, str, datetime, str]] = []
        fp, _ = _assemble(_v2_session())
        self.fingerprints = {("tenant-a", "sess_v2_test"): fp.model_dump_json()}

    async def execute(self, statement, params):  # type: ignore[no-untyped-def]
        sql = " ".join(str(statement).split())
        res = MagicMock()
        if sql.startswith("SELECT 1 FROM candidates"):
            hit = (params["tid"], params["cid"]) in self.candidates
            res.fetchone.return_value = (1,) if hit else None
        elif sql.startswith("INSERT INTO candidate_self_id"):
            self.self_id[(params["tid"], params["cid"])] = (params["sex"], params["race"])
        elif sql.startswith("SELECT s.candidate_id, f.fingerprint"):
            rows = []
            for (tid, _sid), fp in self.fingerprints.items():
                if tid == params["tid"]:
                    sex, race = self.self_id.get((tid, "cand_1"), (None, None))
                    rows.append(("cand_1", fp, _T0, sex, race))
            res.fetchall.return_value = rows
        elif sql.startswith("INSERT INTO fairness_reports"):
            self.reports.append((params["tid"], params["sid"], params["at"], params["body"]))
        elif sql.startswith("SELECT report FROM fairness_reports"):
            mine = sorted(
                (r for r in self.reports if (r[0], r[1]) == (params["tid"], params["sid"])),
                key=lambda r: r[2],
            )
            res.fetchone.return_value = (mine[-1][3],) if mine else None
        elif sql.startswith("SELECT fingerprint, assembled_at FROM fingerprints"):
            fp = self.fingerprints.get((params["tid"], params["sid"]))
            res.fetchone.return_value = (fp, _T0) if fp else None
        else:  # pragma: no cover
            raise AssertionError(sql)
        return res

    async def commit(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _reset_rate_limiter():  # type: ignore[no-untyped-def]
    from services.api import rate_limiter

    rate_limiter._windows.clear()  # noqa: SLF001
    yield
    rate_limiter._windows.clear()  # noqa: SLF001


def _client(db: _FakeDb, tenant: str = "tenant-a") -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_tenant] = lambda: tenant
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def test_self_identification_is_validated_scoped_and_write_only() -> None:
    db = _FakeDb()
    c = _client(db)
    url = "/candidates/cand_1/self-identification"
    assert c.put(url, json={"sex": "female", "race_ethnicity": "asian"}).status_code == 204
    assert db.self_id[("tenant-a", "cand_1")] == ("female", "asian")
    assert c.put(url, json={}).status_code == 204  # both default to decline
    assert db.self_id[("tenant-a", "cand_1")] == ("decline", "decline")
    assert c.put(url, json={"sex": "unknown-value"}).status_code == 422
    assert _client(db, "tenant-b").put(url, json={}).status_code == 404
    assert c.get(url).status_code == 405  # no way to read one candidate's answers


def test_fairness_run_stores_a_report_that_feeds_the_pack() -> None:
    db = _FakeDb()
    c = _client(db)
    assert c.get(f"/compliance/fairness/{_SID}").status_code == 404
    run = c.post(f"/compliance/fairness/{_SID}/run")
    assert run.status_code == 200 and run.json()["n_candidates"] == 1
    assert run.json()["exploratory"] is True
    assert c.get(f"/compliance/fairness/{_SID}").json()["n_candidates"] == 1
    pack = c.get(f"/compliance/pack/{_SID}").json()
    assert pack["bias_audit"]["status"] == "available"
    md = c.get(f"/compliance/pack/{_SID}", params={"format": "markdown"})
    assert md.headers["content-type"].startswith("text/markdown")
    assert "# orchid Compliance Pack" in md.text
    assert _client(db, "tenant-b").post(f"/compliance/fairness/{_SID}/run").status_code == 404


def test_candidate_report_endpoint_is_tenant_scoped() -> None:
    db = _FakeDb()
    ok = _client(db).get("/sessions/sess_v2_test/candidate-report")
    assert ok.status_code == 200 and len(ok.json()["dimensions"]) == 6
    md = _client(db).get("/sessions/sess_v2_test/candidate-report", params={"format": "markdown"})
    assert md.text.startswith("# Your assessment feedback")
    assert _client(db, "tenant-b").get("/sessions/sess_v2_test/candidate-report").status_code == 404


def test_audit_records_exclude_other_scoring_versions() -> None:
    def fp(version: str | None, v: float) -> str:
        body: dict = {"scores": {"verification": v}}
        if version:
            body["provenance"] = {"scoring_version": version}
        return json.dumps(body)

    rows = [
        ("c1", fp("1.0.0", 0.1), _T0 + timedelta(days=5), None, None),  # newer but v1
        ("c1", fp(SCORING_VERSION, 0.9), _T0, None, None),
        ("c2", fp(None, 0.5), _T0, None, None),  # pre-provenance
        ("c3", fp("2.1.0", 0.5), _T0, None, None),
    ]
    recs = audit_records_from_rows(rows)
    assert [r.candidate_id for r in recs] == ["c1"]
    assert recs[0].scores["verification"] == 0.9
