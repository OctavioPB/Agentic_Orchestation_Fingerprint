"""Idempotency keys and indexes against a real PostgreSQL (Sprint 28, ADR-023).

The unit tests fake the store; this checks the SQL itself: ``ON CONFLICT`` under real
concurrency, expiry, and that the DDL and indexes apply twice without error.

Set ``ORCHID_TEST_PG_URL`` to an empty, disposable database, for example
``postgresql+asyncpg://orchid:orchid@localhost:55432/orchid``. Skipped otherwise.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from services.api import idempotency
from services.api.database import _ALL_DDL, _INDEXES

URL = os.getenv("ORCHID_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not URL, reason="ORCHID_TEST_PG_URL not set")


def _run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


async def _setup() -> async_sessionmaker[AsyncSession]:
    engine = create_async_engine(URL or "", pool_size=10)
    async with engine.begin() as conn:
        for _ in range(2):  # startup must be idempotent
            for ddl in [*_ALL_DDL, *_INDEXES]:
                await conn.execute(text(ddl))
        await conn.execute(text("DELETE FROM idempotency_keys"))
        await conn.execute(text("DELETE FROM sessions WHERE tenant_id = 't-e2e'"))
    return async_sessionmaker(engine, expire_on_commit=False)


def test_indexes_exist_after_startup() -> None:
    async def go() -> set[str]:
        factory = await _setup()
        async with factory() as db:
            rows = await db.execute(
                text("SELECT indexname FROM pg_indexes WHERE schemaname='public'")
            )
            return {r[0] for r in rows.fetchall()}

    names = _run(go())
    for ddl in _INDEXES:
        assert ddl.split(" IF NOT EXISTS ")[1].split(" ")[0] in names


def test_concurrent_claims_have_exactly_one_winner() -> None:
    async def go() -> list[object]:
        factory = await _setup()

        async def one() -> object:
            async with factory() as db:
                return await idempotency.claim(
                    db, tenant_id="t", key="k-race", req_hash="h", candidate_id="c"
                )

        return list(await asyncio.gather(*[one() for _ in range(8)]))

    results = _run(go())
    assert sum(isinstance(r, idempotency.Claimed) for r in results) == 1
    assert all(isinstance(r, idempotency.Claimed | idempotency.InProgress) for r in results)


def test_full_lifecycle() -> None:
    async def go() -> dict[str, object]:
        factory = await _setup()
        out: dict[str, object] = {}
        async with factory() as db:
            kw = {"tenant_id": "t", "key": "k1", "candidate_id": "c"}
            out["first"] = await idempotency.claim(db, req_hash="h", **kw)
            out["running"] = await idempotency.claim(db, req_hash="h", **kw)
            out["mismatch"] = await idempotency.claim(db, req_hash="other", **kw)
            out["other_tenant"] = await idempotency.claim(
                db, tenant_id="t2", key="k1", req_hash="h", candidate_id="c"
            )
            await idempotency.complete(
                db, tenant_id="t", key="k1", session_id="s1", response='{"x":1}'
            )
            out["replay"] = await idempotency.claim(db, req_hash="h", **kw)
            # A released claim can be taken again.
            await idempotency.claim(db, tenant_id="t", key="k2", req_hash="h", candidate_id="c")
            await idempotency.release(db, tenant_id="t", key="k2")
            out["after_release"] = await idempotency.claim(
                db, tenant_id="t", key="k2", req_hash="h", candidate_id="c"
            )
            # Release never removes a finished key.
            await idempotency.release(db, tenant_id="t", key="k1")
            out["release_keeps_done"] = await idempotency.claim(db, req_hash="h", **kw)
        return out

    o = _run(go())
    assert isinstance(o["first"], idempotency.Claimed)
    assert isinstance(o["running"], idempotency.InProgress)
    assert isinstance(o["mismatch"], idempotency.Mismatch)
    assert isinstance(o["other_tenant"], idempotency.Claimed)  # keys are per tenant
    assert o["replay"] == idempotency.Replay(response='{"x":1}')
    assert isinstance(o["after_release"], idempotency.Claimed)
    assert o["release_keeps_done"] == idempotency.Replay(response='{"x":1}')


def test_expired_and_abandoned_keys_are_reclaimed() -> None:
    async def go() -> tuple[object, object, object]:
        factory = await _setup()
        t0 = datetime(2026, 1, 1, tzinfo=UTC)
        async with factory() as db:
            await idempotency.claim(
                db, tenant_id="t", key="done", req_hash="h", candidate_id="c", now=t0
            )
            await idempotency.complete(db, tenant_id="t", key="done", session_id="s", response="{}")
            await idempotency.claim(
                db, tenant_id="t", key="dead", req_hash="h", candidate_id="c", now=t0
            )
            soon = t0 + timedelta(minutes=1)
            still_running = await idempotency.claim(
                db, tenant_id="t", key="dead", req_hash="h", candidate_id="c", now=soon
            )
            later = t0 + idempotency.ABANDONED_AFTER + timedelta(seconds=1)
            abandoned = await idempotency.claim(
                db, tenant_id="t", key="dead", req_hash="h", candidate_id="c", now=later
            )
            expired = t0 + idempotency.KEY_TTL + timedelta(seconds=1)
            after_ttl = await idempotency.claim(
                db, tenant_id="t", key="done", req_hash="new", candidate_id="c", now=expired
            )
        return still_running, abandoned, after_ttl

    still_running, abandoned, after_ttl = _run(go())
    assert isinstance(still_running, idempotency.InProgress)
    assert isinstance(abandoned, idempotency.Claimed)
    assert isinstance(after_ttl, idempotency.Claimed)  # an expired key behaves as new


def test_endpoint_retry_creates_one_session(monkeypatch: pytest.MonkeyPatch) -> None:
    from collections.abc import AsyncIterator

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from services.api import sessions, state
    from services.api.auth import create_access_token
    from services.api.dependencies import get_db
    from services.api.session_manager import SessionManager

    _run(_setup())
    # A pool-less engine: TestClient runs the app on its own event loop, and pooled asyncpg
    # connections cannot move between loops.
    factory = async_sessionmaker(create_async_engine(URL or "", poolclass=NullPool))

    async def _db() -> AsyncIterator[AsyncSession]:
        async with factory() as db:
            yield db

    monkeypatch.setattr(state, "session_manager", SessionManager())
    monkeypatch.setattr(state, "timeout_tasks", {})
    monkeypatch.setattr(state, "producer", None)
    app = FastAPI()
    app.include_router(sessions.router)
    app.dependency_overrides[get_db] = _db
    headers = {
        "Authorization": f"Bearer {create_access_token('t-e2e')}",
        "X-Tenant-ID": "t-e2e",
        "Idempotency-Key": "retry-1",
    }
    body = {"candidate_id": "cand-e2e", "scenario_id": "corrupted_warehouse", "tenant_id": "t-e2e"}
    with TestClient(app) as client:
        first = client.post("/sessions", json=body, headers=headers)
        second = client.post("/sessions", json=body, headers=headers)
        changed = client.post("/sessions", json={**body, "candidate_id": "x"}, headers=headers)
    assert first.status_code == second.status_code == 201
    assert second.json() == first.json()
    assert second.headers.get("Idempotent-Replayed") == "true"
    assert "Idempotent-Replayed" not in first.headers
    assert changed.status_code == 422

    async def count() -> int:
        async with factory() as db:
            r = await db.execute(text("SELECT COUNT(*) FROM sessions WHERE tenant_id = 't-e2e'"))
            return int(r.scalar_one())

    assert _run(count()) == 1
