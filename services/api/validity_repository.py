"""Postgres access for the criterion-validity study (Sprint 17, ADR-013).

Criterion records are post-hire HR data supplied by the client. They live in their own
table, are read only by the validity study (never by scoring), and are purged with the
candidate (GDPR erasure) or the tenant.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from services.evaluator.validity import CriterionRecord, StudyConfig, ValidityReport

_COLUMNS = (
    "candidate_id, measured_at, months_since_hire, performance_rating,"
    " rating_scale_min, rating_scale_max, ramp_achieved, retained_12m"
)


async def known_candidates(
    db: AsyncSession, tenant_id: str, candidate_ids: Iterable[str]
) -> set[str]:
    wanted = set(candidate_ids)
    if not wanted:
        return set()
    rows = (
        await db.execute(
            text("SELECT candidate_id FROM candidates WHERE tenant_id = :tid"),
            {"tid": tenant_id},
        )
    ).fetchall()
    return wanted & {r[0] for r in rows}


async def upsert_criteria(
    db: AsyncSession, tenant_id: str, records: Iterable[CriterionRecord]
) -> int:
    n = 0
    for rec in records:
        await db.execute(
            text(
                f"INSERT INTO criterion_outcomes (tenant_id, {_COLUMNS})"  # noqa: S608
                " VALUES (:tid, :cid, :at, :months, :perf, :smin, :smax, :ramp, :kept)"
                " ON CONFLICT (tenant_id, candidate_id, measured_at) DO UPDATE SET"
                " months_since_hire = EXCLUDED.months_since_hire,"
                " performance_rating = EXCLUDED.performance_rating,"
                " rating_scale_min = EXCLUDED.rating_scale_min,"
                " rating_scale_max = EXCLUDED.rating_scale_max,"
                " ramp_achieved = EXCLUDED.ramp_achieved,"
                " retained_12m = EXCLUDED.retained_12m,"
                " uploaded_at = NOW()"
            ),
            {
                "tid": tenant_id,
                "cid": rec.candidate_id,
                "at": rec.measured_at,
                "months": rec.months_since_hire,
                "perf": rec.performance_rating,
                "smin": rec.rating_scale_min,
                "smax": rec.rating_scale_max,
                "ramp": rec.ramp_achieved,
                "kept": rec.retained_12m,
            },
        )
        n += 1
    await db.commit()
    return n


async def load_criteria(db: AsyncSession, tenant_id: str) -> list[CriterionRecord]:
    rows = (
        await db.execute(
            text(f"SELECT {_COLUMNS} FROM criterion_outcomes WHERE tenant_id = :tid"),  # noqa: S608
            {"tid": tenant_id},
        )
    ).fetchall()
    return [
        CriterionRecord(
            candidate_id=r[0],
            measured_at=r[1],
            months_since_hire=r[2],
            performance_rating=r[3],
            rating_scale_min=r[4],
            rating_scale_max=r[5],
            ramp_achieved=r[6],
            retained_12m=r[7],
        )
        for r in rows
    ]


async def delete_criteria(db: AsyncSession, tenant_id: str) -> None:
    await db.execute(
        text("DELETE FROM criterion_outcomes WHERE tenant_id = :tid"), {"tid": tenant_id}
    )
    await db.commit()


async def save_study_config(db: AsyncSession, tenant_id: str, config: StudyConfig) -> None:
    await db.execute(
        text(
            "INSERT INTO validity_studies (tenant_id, config, updated_at)"
            " VALUES (:tid, :body, :at)"
            " ON CONFLICT (tenant_id) DO UPDATE SET"
            " config = EXCLUDED.config, updated_at = EXCLUDED.updated_at"
        ),
        {"tid": tenant_id, "body": config.model_dump_json(), "at": datetime.now(UTC)},
    )
    await db.commit()


async def load_study_config(db: AsyncSession, tenant_id: str) -> StudyConfig:
    row = (
        await db.execute(
            text("SELECT config FROM validity_studies WHERE tenant_id = :tid"),
            {"tid": tenant_id},
        )
    ).fetchone()
    return StudyConfig.model_validate_json(row[0]) if row else StudyConfig()


async def save_report(db: AsyncSession, report: ValidityReport) -> str:
    report_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO validity_reports (report_id, tenant_id, version, generated_at, report)"
            " VALUES (:rid, :tid, :ver, :at, :body)"
        ),
        {
            "rid": report_id,
            "tid": report.tenant_id,
            "ver": report.version,
            "at": report.generated_at,
            "body": report.model_dump_json(),
        },
    )
    await db.commit()
    return report_id


async def latest_report(db: AsyncSession, tenant_id: str) -> ValidityReport | None:
    row = (
        await db.execute(
            text(
                "SELECT report FROM validity_reports WHERE tenant_id = :tid"
                " ORDER BY generated_at DESC LIMIT 1"
            ),
            {"tid": tenant_id},
        )
    ).fetchone()
    return ValidityReport.model_validate_json(row[0]) if row else None
