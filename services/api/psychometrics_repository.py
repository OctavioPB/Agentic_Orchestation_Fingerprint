"""Postgres access for psychometric calibration (Sprint 16, ADR-012)."""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from services.evaluator.psychometrics import PsychometricReport, ScoredSession


def sessions_from_rows(rows: list[tuple[Any, ...]]) -> list[ScoredSession]:
    """Latest fingerprint per (candidate, scenario).

    ``rows``: (candidate_id, scenario_id, fingerprint_json, assembled_at), any order. One
    observation per candidate and scenario keeps the MFRM's local-independence assumption.
    """
    latest: dict[tuple[str, str], tuple[Any, ...]] = {}
    for row in rows:
        key = (row[0], row[1])
        if key not in latest or (row[3] and row[3] > latest[key][3]):
            latest[key] = row
    out = []
    for (cid, sid), row in sorted(latest.items()):
        fp = json.loads(row[2]) if isinstance(row[2], str) else row[2]
        out.append(ScoredSession(candidate_id=cid, scenario_id=sid, fingerprint=fp))
    return out


async def load_sessions(db: AsyncSession, tenant_id: str) -> list[ScoredSession]:
    rows = (
        await db.execute(
            text(
                "SELECT s.candidate_id, s.scenario_id, f.fingerprint, f.assembled_at"
                " FROM fingerprints f"
                " JOIN sessions s ON s.session_id = f.session_id AND s.tenant_id = f.tenant_id"
                " WHERE f.tenant_id = :tid"
            ),
            {"tid": tenant_id},
        )
    ).fetchall()
    return sessions_from_rows([tuple(r) for r in rows])


async def tenants_with_fingerprints(db: AsyncSession) -> list[str]:
    rows = (await db.execute(text("SELECT DISTINCT tenant_id FROM fingerprints"), {})).fetchall()
    return sorted(r[0] for r in rows)


async def save_calibration(db: AsyncSession, report: PsychometricReport) -> str:
    calibration_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO psychometric_calibrations"
            " (calibration_id, tenant_id, version, generated_at, report)"
            " VALUES (:cid, :tid, :ver, :at, :body)"
        ),
        {
            "cid": calibration_id,
            "tid": report.tenant_id,
            "ver": report.version,
            "at": report.generated_at,
            "body": report.model_dump_json(),
        },
    )
    await db.commit()
    return calibration_id


async def latest_calibration(db: AsyncSession, tenant_id: str) -> PsychometricReport | None:
    row = (
        await db.execute(
            text(
                "SELECT report FROM psychometric_calibrations WHERE tenant_id = :tid"
                " ORDER BY generated_at DESC LIMIT 1"
            ),
            {"tid": tenant_id},
        )
    ).fetchone()
    return PsychometricReport.model_validate_json(row[0]) if row else None
