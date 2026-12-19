"""Persistence for the fairness monitor (Sprint 15, ADR-010).

Self-identification lives in its own table and is read only here, to build
``AuditRecord``s for the fairness report. Scoring code never imports this module.
Used by the compliance API and the ``orchid_fairness_monitor`` DAG.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from services.evaluator.comparability import is_comparable
from services.evaluator.fairness import AuditRecord, FairnessReport

logger = structlog.get_logger(__name__)


def audit_records_from_rows(rows: list[tuple[Any, ...]]) -> list[AuditRecord]:
    """One record per candidate: their latest fingerprint for the scenario, among those
    scored under the current major scoring version (others would mix formulas).

    ``rows``: (candidate_id, fingerprint_json, assembled_at, sex, race_ethnicity), any order.
    """
    latest: dict[str, tuple[Any, ...]] = {}
    excluded = 0
    for cid, fp_json, assembled_at, sex, race in rows:
        fp = json.loads(fp_json) if isinstance(fp_json, str) else fp_json
        if not is_comparable(fp):
            excluded += 1
            continue
        row = (cid, fp, assembled_at, sex, race)
        if cid not in latest or (assembled_at and assembled_at > latest[cid][2]):
            latest[cid] = row
    if excluded:
        logger.info("fairness_incomparable_fingerprints_excluded", n=excluded)
    out: list[AuditRecord] = []
    for cid, fp, assembled_at, sex, race in latest.values():
        judge = fp.get("judge_reliability") or {}
        out.append(
            AuditRecord(
                candidate_id=cid,
                scores=dict(fp.get("scores") or {}),
                sex=sex,
                race_ethnicity=race,
                fault_outcomes={
                    o["fault_id"]: bool(o["caught"]) for o in fp.get("fault_outcomes") or []
                },
                assembled_at=assembled_at,
                judge_band=judge.get("band"),
            )
        )
    return sorted(out, key=lambda r: r.candidate_id)


async def load_audit_records(
    db: AsyncSession, tenant_id: str, scenario_id: str
) -> list[AuditRecord]:
    rows = (
        await db.execute(
            text(
                "SELECT s.candidate_id, f.fingerprint, f.assembled_at,"
                "       ci.sex, ci.race_ethnicity"
                " FROM fingerprints f"
                " JOIN sessions s ON s.session_id = f.session_id AND s.tenant_id = f.tenant_id"
                " LEFT JOIN candidate_self_id ci"
                "   ON ci.candidate_id = s.candidate_id AND ci.tenant_id = s.tenant_id"
                " WHERE f.tenant_id = :tid AND s.scenario_id = :sid"
            ),
            {"tid": tenant_id, "sid": scenario_id},
        )
    ).fetchall()
    return audit_records_from_rows([tuple(r) for r in rows])


async def tenant_scenarios(db: AsyncSession) -> list[tuple[str, str]]:
    """Every (tenant, scenario) pair that has at least one fingerprint."""
    rows = (
        await db.execute(
            text(
                "SELECT DISTINCT f.tenant_id, s.scenario_id FROM fingerprints f"
                " JOIN sessions s ON s.session_id = f.session_id AND s.tenant_id = f.tenant_id"
            ),
            {},
        )
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


async def save_report(db: AsyncSession, report: FairnessReport) -> str:
    report_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO fairness_reports"
            " (report_id, tenant_id, scenario_id, version, generated_at, report)"
            " VALUES (:rid, :tid, :sid, :ver, :at, :body)"
        ),
        {
            "rid": report_id,
            "tid": report.tenant_id,
            "sid": report.scenario_id,
            "ver": report.version,
            "at": report.generated_at,
            "body": report.model_dump_json(),
        },
    )
    await db.commit()
    return report_id


async def latest_report(
    db: AsyncSession, tenant_id: str, scenario_id: str
) -> FairnessReport | None:
    row = (
        await db.execute(
            text(
                "SELECT report FROM fairness_reports"
                " WHERE tenant_id = :tid AND scenario_id = :sid"
                " ORDER BY generated_at DESC LIMIT 1"
            ),
            {"tid": tenant_id, "sid": scenario_id},
        )
    ).fetchone()
    return FairnessReport.model_validate_json(row[0]) if row else None


async def upsert_self_id(
    db: AsyncSession,
    tenant_id: str,
    candidate_id: str,
    sex: str | None,
    race_ethnicity: str | None,
) -> None:
    await db.execute(
        text(
            "INSERT INTO candidate_self_id"
            " (tenant_id, candidate_id, sex, race_ethnicity, collected_at)"
            " VALUES (:tid, :cid, :sex, :race, :now)"
            " ON CONFLICT (tenant_id, candidate_id) DO UPDATE SET"
            "  sex = EXCLUDED.sex, race_ethnicity = EXCLUDED.race_ethnicity,"
            "  collected_at = EXCLUDED.collected_at"
        ),
        {
            "tid": tenant_id,
            "cid": candidate_id,
            "sex": sex,
            "race": race_ethnicity,
            "now": datetime.now(UTC),
        },
    )
    await db.commit()
