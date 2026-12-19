"""Demo endpoint — issues a pre-seeded JWT for the 'demo' tenant.

Hit GET /auth/demo-token from the dashboard login page to skip manual
token entry during demos and sales calls. Seeds 4 synthetic sessions the
first time it is called; idempotent on repeat calls.

The fingerprints come from ``data/synthetic/demo/demo_fingerprints.json``, produced by the
real assembler from scripted synthetic sessions (``build_demo_fingerprints.py``), so the
demo shows exactly what the current scoring produces. A demo tenant seeded with older
fixtures is re-seeded.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path

import structlog
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from services.api.auth import create_access_token
from services.api.dependencies import get_db

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])

_DEMO_TENANT = "demo"
_DEMO_ADMIN_KEY = "demo-admin-key"
_FIXTURE = (
    Path(__file__).resolve().parents[2] / "data" / "synthetic" / "demo" / "demo_fingerprints.json"
)
# Marker of a current fixture: only fingerprints with the full evidence catalogue count.
_CURRENT_MARKER = '%"evidence_version": "evidence-1"%'


class DemoTokenResponse(BaseModel):
    token: str
    tenant_id: str
    seeded: bool
    admin_key: str


@cache
def _demo_rows() -> list[dict]:  # type: ignore[type-arg]
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


async def _seed_demo(db: AsyncSession) -> bool:
    """Insert (or refresh) the demo sessions. Returns True if anything was written."""
    rows = _demo_rows()
    current = await db.execute(
        text(
            "SELECT COUNT(*) FROM fingerprints WHERE tenant_id = :tid AND fingerprint LIKE :marker"
        ),
        {"tid": _DEMO_TENANT, "marker": _CURRENT_MARKER},
    )
    if (current.scalar() or 0) >= len(rows):
        return False

    now = datetime.now(UTC)
    for i, row in enumerate(rows):
        fp = row["fingerprint"]
        name = row["name"]
        started_at = now - timedelta(days=len(rows) - i, hours=i * 2)
        ended_at = started_at + timedelta(seconds=row["duration_sec"])
        assembled_at = ended_at + timedelta(minutes=4)

        await db.execute(
            text(
                "INSERT INTO candidates (candidate_id, tenant_id, email, name, created_at)"
                " VALUES (:cid, :tid, :email, :name, :now)"
                " ON CONFLICT (candidate_id) DO NOTHING"
            ),
            {
                "cid": fp["candidate_id"],
                "tid": _DEMO_TENANT,
                "email": f"{name.lower().replace(' ', '.')}@demo.orchid.ai",
                "name": name,
                "now": started_at,
            },
        )
        await db.execute(
            text(
                "INSERT INTO sessions"
                " (session_id, candidate_id, scenario_id, tenant_id, state, started_at, ended_at)"
                " VALUES (:sid, :cid, :scen, :tid, 'completed', :start, :end)"
                " ON CONFLICT (session_id) DO UPDATE SET scenario_id = EXCLUDED.scenario_id,"
                " started_at = EXCLUDED.started_at, ended_at = EXCLUDED.ended_at"
            ),
            {
                "sid": fp["session_id"],
                "cid": fp["candidate_id"],
                "scen": fp["scenario_id"],
                "tid": _DEMO_TENANT,
                "start": started_at,
                "end": ended_at,
            },
        )
        await db.execute(
            text(
                "INSERT INTO fingerprints (session_id, tenant_id, fingerprint, assembled_at)"
                " VALUES (:sid, :tid, :fp, :now)"
                " ON CONFLICT (session_id) DO UPDATE SET fingerprint = EXCLUDED.fingerprint,"
                " assembled_at = EXCLUDED.assembled_at"
            ),
            {
                "sid": fp["session_id"],
                "tid": _DEMO_TENANT,
                "fp": json.dumps(fp),
                "now": assembled_at,
            },
        )

    await db.commit()
    from services.api.cache import fingerprint_cache  # noqa: PLC0415

    fingerprint_cache.clear_tenant(_DEMO_TENANT)  # drop fingerprints cached before a refresh
    logger.info("demo_tenant_seeded", sessions=len(rows))
    return True


@router.get("/demo-token", response_model=DemoTokenResponse)
async def get_demo_token(db: AsyncSession = Depends(get_db)) -> DemoTokenResponse:
    """Issue a signed JWT for the 'demo' tenant and seed it with synthetic data.

    No authentication required — safe for public demo environments.
    Idempotent: calling it multiple times will not duplicate data.
    """
    seeded = await _seed_demo(db)
    token = create_access_token(_DEMO_TENANT)
    logger.info("demo_token_issued", tenant_id=_DEMO_TENANT, seeded=seeded)
    return DemoTokenResponse(
        token=token, tenant_id=_DEMO_TENANT, seeded=seeded, admin_key=_DEMO_ADMIN_KEY
    )
