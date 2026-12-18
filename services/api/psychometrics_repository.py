"""Postgres access for psychometric calibration (Sprint 16, ADR-012)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from services.evaluator.comparability import is_comparable
from services.evaluator.psychometrics import PsychometricReport, ScoredSession

logger = structlog.get_logger(__name__)


def sessions_from_rows(rows: list[tuple[Any, ...]]) -> list[ScoredSession]:
    """Latest fingerprint per (candidate, scenario), among those scored under the current
    major scoring version (mixing formulas would read as differences between people).

    ``rows``: (candidate_id, scenario_id, fingerprint_json, assembled_at), any order. One
    observation per candidate and scenario keeps the MFRM's local-independence assumption.
    Used by the psychometric calibration and the validity study.
    """
    latest: dict[tuple[str, str], tuple[Any, ...]] = {}
    excluded = 0
    for cid, sid, fp_json, assembled_at in rows:
        fp = json.loads(fp_json) if isinstance(fp_json, str) else fp_json
        if not is_comparable(fp):
            excluded += 1
            continue
        key = (cid, sid)
        if key not in latest or (assembled_at and assembled_at > latest[key][3]):
            latest[key] = (cid, sid, fp, assembled_at)
    if excluded:
        logger.info("psychometrics_incomparable_fingerprints_excluded", n=excluded)
    return [
        ScoredSession(candidate_id=cid, scenario_id=sid, fingerprint=row[2])
        for (cid, sid), row in sorted(latest.items())
    ]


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
