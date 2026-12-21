"""Calibration Studio API (Sprint 13) with an in-memory fake of the ratings table."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.api.auth import get_current_tenant
from services.api.calibration import router
from services.api.dependencies import get_db
from services.evaluator.calibration import load_calibration_set

_CAL = load_calibration_set("v1")


class _FakeRatingsDb:
    """Implements just the two statements the router issues, keyed like the real PK."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str, str], tuple[int, int, int]] = {}
        self.commits = 0

    async def execute(self, statement, params):  # type: ignore[no-untyped-def]
        sql = str(statement)
        if sql.startswith("INSERT INTO calibration_ratings"):
            key = (params["tid"], params["ver"], params["rid"], params["iid"])
            self.rows[key] = (params["c"], params["s"], params["r"])
            return MagicMock()
        assert sql.startswith("SELECT rater_id")
        out = [
            (rid, iid, *vals)
            for (tid, ver, rid, iid), vals in self.rows.items()
            if tid == params["tid"]
            and ver == params["ver"]
            and ("rid" not in params or rid == params["rid"])
        ]
        return MagicMock(fetchall=MagicMock(return_value=out))

    async def commit(self) -> None:
        self.commits += 1


@pytest.fixture(autouse=True)
def _reset_rate_limiter():  # type: ignore[no-untyped-def]
    from services.api import rate_limiter

    rate_limiter._windows.clear()  # noqa: SLF001
    yield
    rate_limiter._windows.clear()  # noqa: SLF001


@pytest.fixture()
def db() -> _FakeRatingsDb:
    return _FakeRatingsDb()


def _client(db: _FakeRatingsDb, tenant: str = "tenant-a") -> TestClient:
    app = FastAPI()
    app.include_router(router)

    async def _db():  # type: ignore[no-untyped-def]
        yield db

    app.dependency_overrides[get_current_tenant] = lambda: tenant
    app.dependency_overrides[get_db] = _db
    return TestClient(app)


def _rate(client: TestClient, rater: str, item: str, v: int = 5):  # type: ignore[no-untyped-def]
    return client.put(
        "/calibration/v1/ratings",
        json={
            "rater_id": rater,
            "item_id": item,
            "clarity": v,
            "specificity": v,
            "context_richness": v,
        },
    )


class TestItems:
    def test_lists_every_item_blind(self, db: _FakeRatingsDb) -> None:
        resp = _client(db).get("/calibration/v1/items")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["items"]) == 30
        assert data["rubric_version"] == "bars-v1"
        assert "coverage_band" not in resp.text
        assert set(data["items"][0]) == {"item_id", "scenario", "agent", "prompt"}

    def test_unknown_set_is_404(self, db: _FakeRatingsDb) -> None:
        assert _client(db).get("/calibration/v9/items").status_code == 404


class TestRatings:
    def test_upsert_latest_wins(self, db: _FakeRatingsDb) -> None:
        c = _client(db)
        item = _CAL.item_ids[0]
        assert _rate(c, "sme-01", item, 3).status_code == 200
        assert _rate(c, "sme-01", item, 8).status_code == 200
        saved = c.get("/calibration/v1/ratings", params={"rater_id": "sme-01"}).json()
        assert [r["clarity"] for r in saved["ratings"]] == [8]

    @pytest.mark.parametrize("rater", ["jane@corp.com", "has space", "", "x" * 65])
    def test_rater_must_be_a_pseudonym(self, db: _FakeRatingsDb, rater: str) -> None:
        assert _rate(_client(db), rater, _CAL.item_ids[0]).status_code == 422

    @pytest.mark.parametrize("value", [-1, 11])
    def test_scale_bounds(self, db: _FakeRatingsDb, value: int) -> None:
        assert _rate(_client(db), "sme-01", _CAL.item_ids[0], value).status_code == 422

    def test_unknown_item_is_404(self, db: _FakeRatingsDb) -> None:
        assert _rate(_client(db), "sme-01", "cal-999").status_code == 404

    def test_tenants_are_isolated(self, db: _FakeRatingsDb) -> None:
        _rate(_client(db, "tenant-a"), "sme-01", _CAL.item_ids[0])
        other = _client(db, "tenant-b").get("/calibration/v1/report").json()
        assert other["n_items_rated"] == 0


class TestReport:
    def test_collecting_until_enough_overlap(self, db: _FakeRatingsDb) -> None:
        c = _client(db)
        _rate(c, "sme-01", _CAL.item_ids[0])
        report = c.get("/calibration/v1/report").json()
        assert report["status"] == "collecting"
        assert report["n_raters"] == 1

    def test_ready_with_two_full_raters(self, db: _FakeRatingsDb) -> None:
        c = _client(db)
        for n, item in enumerate(_CAL.item_ids):
            _rate(c, "sme-01", item, n % 11)
            _rate(c, "sme-02", item, n % 11)
        report = c.get("/calibration/v1/report").json()
        assert report["status"] == "ready"
        assert report["sme"]["alpha"] == 1.0
        assert report["sme"]["band"] == "high"

    def test_items_withheld_from_rater_who_has_not_finished(self, db: _FakeRatingsDb) -> None:
        c = _client(db)
        _rate(c, "sme-01", _CAL.item_ids[0])
        partial = c.get("/calibration/v1/report", params={"rater_id": "sme-01"}).json()
        assert partial["items"] == []
        for item in _CAL.item_ids:
            _rate(c, "sme-01", item)
        done = c.get("/calibration/v1/report", params={"rater_id": "sme-01"}).json()
        assert len(done["items"]) == 30

    def test_no_pairwise_summary_without_a_run(self, db: _FakeRatingsDb) -> None:
        assert _client(db).get("/calibration/v1/report").json()["pairwise"] is None

    def test_pairwise_summary_is_aggregate_only(
        self, db: _FakeRatingsDb, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from services.api import calibration as api
        from services.evaluator.pairwise import Comparison, load_anchor_set, new_run

        anchors = load_anchor_set("v1")
        comparisons = [
            Comparison(sub_dimension="clarity", first_id=a, second_id=b, verdict="B")
            for a, b in (("clarity-2", "clarity-5"), ("clarity-5", "clarity-8"))
        ]
        run = new_run(
            comparisons, set_version="v1", anchors=anchors, model_id="m", length_probe=False
        )
        seen: list[tuple[str, str, str]] = []

        def fake_load(set_version: str, model_id: str, anchor_version: str):  # type: ignore[no-untyped-def]
            seen.append((set_version, model_id, anchor_version))
            return run

        monkeypatch.setattr(api, "load_pairwise_run", fake_load)
        c = _client(db)
        _rate(c, "sme-01", _CAL.item_ids[0])
        report = c.get("/calibration/v1/report", params={"rater_id": "sme-01"}).json()
        assert seen == [("v1", api._SHADOW_MODEL, "anchors-v1")]  # noqa: SLF001
        assert report["items"] == []  # still withheld from the unfinished rater
        pw = report["pairwise"]
        assert pw["model_id"] == "m" and pw["anchor_version"] == "anchors-v1"
        assert pw["n_comparisons"] == 2
        assert set(pw) == {
            "model_id",
            "anchor_version",
            "run_at",
            "n_comparisons",
            "position_consistency",
            "vs_sme_spearman",
            "vs_sme_bracket_hit_rate",
            "by_sub_dimension",
            "flags",
        }
