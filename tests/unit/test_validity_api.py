"""Criterion-validity API and repository (Sprint 17, ADR-013)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.unit.test_validity import _cohort

from services.api.auth import get_current_tenant
from services.api.dependencies import get_db
from services.api.validity import router

_T0 = datetime(2026, 12, 1, tzinfo=UTC)


class _FakeDb:
    """Just enough SQL for the validity router, keyed by statement prefix."""

    def __init__(self, n: int = 120) -> None:
        sessions, records = _cohort(n)
        self.fingerprints = [
            ("tenant-a", s.candidate_id, s.scenario_id, json.dumps(s.fingerprint)) for s in sessions
        ]
        self.candidates = {("tenant-a", s.candidate_id) for s in sessions}
        self.hires = records
        self.criteria: dict[tuple[str, str, date], dict[str, Any]] = {}
        self.studies: dict[str, str] = {}
        self.reports: list[tuple[str, datetime, str]] = []

    async def execute(self, statement, params):  # type: ignore[no-untyped-def]
        sql = " ".join(str(statement).split())
        res = MagicMock()
        tid = params.get("tid")
        if sql.startswith("SELECT s.candidate_id, s.scenario_id, f.fingerprint"):
            res.fetchall.return_value = [
                (c, s, fp, _T0) for t, c, s, fp in self.fingerprints if t == tid
            ]
        elif sql.startswith("SELECT report FROM psychometric_calibrations"):
            res.fetchone.return_value = None
        elif sql.startswith("SELECT candidate_id FROM candidates"):
            res.fetchall.return_value = [(c,) for t, c in self.candidates if t == tid]
        elif sql.startswith("INSERT INTO criterion_outcomes"):
            self.criteria[(tid, params["cid"], params["at"])] = params
        elif sql.startswith("SELECT candidate_id, measured_at"):
            res.fetchall.return_value = [
                (
                    p["cid"],
                    p["at"],
                    p["months"],
                    p["perf"],
                    p["smin"],
                    p["smax"],
                    p["ramp"],
                    p["kept"],
                )
                for (t, _, _), p in self.criteria.items()
                if t == tid
            ]
        elif sql.startswith("DELETE FROM criterion_outcomes"):
            self.criteria = {k: v for k, v in self.criteria.items() if k[0] != tid}
        elif sql.startswith("INSERT INTO validity_studies"):
            self.studies[tid] = params["body"]
        elif sql.startswith("SELECT config FROM validity_studies"):
            res.fetchone.return_value = (self.studies[tid],) if tid in self.studies else None
        elif sql.startswith("INSERT INTO validity_reports"):
            self.reports.append((tid, params["at"], params["body"]))
        elif sql.startswith("SELECT report FROM validity_reports"):
            mine = sorted((r for r in self.reports if r[0] == tid), key=lambda r: r[1])
            res.fetchone.return_value = (mine[-1][2],) if mine else None
        else:  # pragma: no cover
            raise AssertionError(sql)
        return res

    async def commit(self) -> None:
        pass


def _client(db: _FakeDb, tenant: str = "tenant-a") -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_tenant] = lambda: tenant
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _payload(records) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    return {"records": [json.loads(r.model_dump_json()) for r in records]}


def test_study_config_defaults_and_round_trip() -> None:
    c = _client(_FakeDb())
    assert c.get("/validity/study").json()["design"] == "predictive"
    body = {"design": "concurrent", "criterion_reliability": None, "min_months_since_hire": 6}
    assert c.put("/validity/study", json=body).status_code == 200
    got = c.get("/validity/study").json()
    assert got["design"] == "concurrent" and got["criterion_reliability"] is None


def test_upload_rejects_unknown_candidates() -> None:
    db = _FakeDb()
    c = _client(db)
    payload = _payload(db.hires[:5])
    payload["records"].append({**payload["records"][0], "candidate_id": "stranger"})
    res = c.post("/validity/criteria", json=payload).json()
    assert res == {"accepted": 5, "rejected_unknown_candidates": ["stranger"]}
    assert len(db.criteria) == 5


def test_upload_validates_records() -> None:
    c = _client(_FakeDb())
    bad = {
        "records": [{"candidate_id": "c0000", "measured_at": "2027-06-01", "months_since_hire": 9}]
    }
    assert c.post("/validity/criteria", json=bad).status_code == 422
    assert c.post("/validity/criteria", json={"records": []}).status_code == 422


def test_analyze_and_read_report() -> None:
    db = _FakeDb()
    c = _client(db)
    assert c.get("/validity/report").status_code == 404
    c.post("/validity/criteria", json=_payload(db.hires))
    report = c.post("/validity/analyze")
    assert report.status_code == 200
    body = report.json()
    assert body["n_with_criteria"] == 120
    assert body["composite_source"] == "mean_z"
    assert "c0001" not in report.text
    assert c.get("/validity/report").json()["generated_at"] == body["generated_at"]


def test_withdraw_removes_criteria() -> None:
    db = _FakeDb()
    c = _client(db)
    c.post("/validity/criteria", json=_payload(db.hires))
    assert c.delete("/validity/criteria").status_code == 204
    assert c.post("/validity/analyze").json()["n_with_criteria"] == 0


def test_tenant_isolation() -> None:
    db = _FakeDb()
    a, b = _client(db), _client(db, "tenant-b")
    a.post("/validity/criteria", json=_payload(db.hires))
    assert b.post("/validity/criteria", json=_payload(db.hires[:3])).json()["accepted"] == 0
    assert b.post("/validity/analyze").status_code == 404
    assert b.get("/validity/report").status_code == 404
