"""Psychometric calibration report, repository and API (Sprint 16, ADR-012)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.unit.psychometric_sim import fingerprint, mfrm_cohort

from services.api.auth import get_current_tenant
from services.api.dependencies import get_db
from services.api.psychometrics import router
from services.api.psychometrics_repository import sessions_from_rows
from services.evaluator.mfrm import DIMENSIONS, categorize
from services.evaluator.psychometrics import ScoredSession, build_report, measure_session

_T0 = datetime(2026, 12, 1, tzinfo=UTC)
_MID = [0.125, 0.375, 0.625, 0.875]  # one score per category


def _cohort_sessions(n: int = 200) -> list[ScoredSession]:
    """Turn a simulated MFRM cohort into fingerprints (one per candidate and scenario)."""
    obs, _ = mfrm_cohort(n=n, linkers=40)
    by_key: dict[tuple[str, str], dict] = {}
    for o in obs:
        fp = by_key.setdefault(
            (o.person, o.scenario),
            fingerprint(
                {},
                shadow_model=o.rater.split("|")[0] if "shadow" in o.rater else "shadow-m1",
                scenario_id=o.scenario,
            ),
        )
        fp["scores"][o.item] = _MID[o.category]
        if o.item == "decomposition_score":
            fp["provenance"]["shadow_model_id"] = o.rater.split("|")[0]
    return [
        ScoredSession(candidate_id=p, scenario_id=s, fingerprint=fp)
        for (p, s), fp in sorted(by_key.items())
    ]


def test_midpoints_round_trip_to_their_category() -> None:
    assert [categorize(v) for v in _MID] == [0, 1, 2, 3]


def test_sessions_from_rows_keeps_latest_per_candidate_and_scenario() -> None:
    old, new = fingerprint({"verification": 0.1}), fingerprint({"verification": 0.9})
    rows = [
        ("c1", "s1", json.dumps(old), _T0),
        ("c1", "s1", json.dumps(new), _T0 + timedelta(days=1)),
        ("c1", "s2", old, _T0),
    ]
    out = sessions_from_rows(rows)
    assert [(s.candidate_id, s.scenario_id) for s in out] == [("c1", "s1"), ("c1", "s2")]
    assert out[0].fingerprint["scores"]["verification"] == 0.9


def test_build_report_and_measure_a_session() -> None:
    sessions = _cohort_sessions()
    report = build_report(sessions, tenant_id="t", max_profiles=3, restarts=2)
    assert report.mfrm.status == "exploratory"  # 120 per scenario < 200
    assert report.mfrm.linking_design == "common_persons"
    assert set(report.profiles) == {"scenario_a", "scenario_b"}
    assert "p0001" not in report.model_dump_json()  # aggregates only

    fp = fingerprint({d: 0.625 for d in DIMENSIONS}, scenario_id="scenario_b")
    m = measure_session("sess-1", "scenario_b", fp, report)
    assert m.scale.status == "measured" and m.scale.calibration_status == "exploratory"
    assert m.profile.status == "assigned"
    assert m.calibrated_at == report.generated_at


def test_measure_without_calibration_says_so() -> None:
    m = measure_session("sess-1", "scenario_a", fingerprint({"verification": 0.5}), None)
    assert m.scale.status == m.profile.status == "not_calibrated"
    assert "no psychometric calibration" in (m.scale.reason or "")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


class _FakeDb:
    def __init__(self, sessions: list[ScoredSession]) -> None:
        self.rows = [
            ("tenant-a", s.candidate_id, s.scenario_id, json.dumps(s.fingerprint)) for s in sessions
        ]
        self.calibrations: list[tuple[str, datetime, str]] = []
        self.fingerprints = {
            ("tenant-a", "sess-1"): json.dumps(
                fingerprint({d: 0.625 for d in DIMENSIONS}, scenario_id="scenario_a")
            )
        }

    async def execute(self, statement, params):  # type: ignore[no-untyped-def]
        sql = " ".join(str(statement).split())
        res = MagicMock()
        if sql.startswith("SELECT s.candidate_id, s.scenario_id, f.fingerprint"):
            res.fetchall.return_value = [
                (c, s, fp, _T0) for t, c, s, fp in self.rows if t == params["tid"]
            ]
        elif sql.startswith("INSERT INTO psychometric_calibrations"):
            self.calibrations.append((params["tid"], params["at"], params["body"]))
        elif sql.startswith("SELECT report FROM psychometric_calibrations"):
            mine = sorted(
                (c for c in self.calibrations if c[0] == params["tid"]), key=lambda c: c[1]
            )
            res.fetchone.return_value = (mine[-1][2],) if mine else None
        elif sql.startswith("SELECT fingerprint, assembled_at FROM fingerprints"):
            fp = self.fingerprints.get((params["tid"], params["sid"]))
            res.fetchone.return_value = (fp, _T0) if fp else None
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


def test_api_calibrate_read_and_measure() -> None:
    db = _FakeDb(_cohort_sessions(n=120))
    c = _client(db)
    assert c.get("/psychometrics/calibration").status_code == 404
    before = c.get("/sessions/sess-1/measurement").json()
    assert before["scale"]["status"] == "not_calibrated"

    run = c.post("/psychometrics/calibrate")
    assert run.status_code == 200
    assert run.json()["mfrm"]["status"] == "exploratory"
    assert c.get("/psychometrics/calibration").json()["mfrm"]["n_persons"] == 120

    after = c.get("/sessions/sess-1/measurement").json()
    assert after["scale"]["status"] == "measured"
    assert after["profile"]["status"] in {"assigned", "not_calibrated"}


def test_api_is_tenant_scoped() -> None:
    db = _FakeDb(_cohort_sessions(n=60))
    other = _client(db, "tenant-b")
    assert other.post("/psychometrics/calibrate").status_code == 404
    assert other.get("/sessions/sess-1/measurement").status_code == 404


def test_sessions_from_rows_exclude_other_major_scoring_versions() -> None:
    from services.evaluator.comparability import is_comparable, scoring_major

    current = fingerprint({"verification": 0.9})
    patch = fingerprint({"verification": 0.8})
    patch["provenance"]["scoring_version"] = "3.0.7"
    legacy = fingerprint({"verification": 0.1})
    legacy["provenance"]["scoring_version"] = "2.1.0"
    bare = {"scores": {"verification": 0.5}}
    rows = [
        ("c1", "s1", json.dumps(current), _T0),
        ("c1", "s1", json.dumps(legacy), _T0 + timedelta(days=3)),
        ("c2", "s1", json.dumps(bare), _T0),
        ("c3", "s1", json.dumps(patch), _T0),
    ]
    out = sessions_from_rows(rows)
    assert [(s.candidate_id, s.fingerprint["scores"]["verification"]) for s in out] == [
        ("c1", 0.9),
        ("c3", 0.8),
    ]
    assert scoring_major("10.2.0") == 10 and scoring_major("x") is None
    assert not is_comparable(bare)
