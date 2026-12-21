"""SQLAlchemy async engine and session factory.

Uses asyncpg driver. Connection URL is read from TENANT_DB_URL env var.
Call init_db() once at application startup to create all tables.
"""

from __future__ import annotations

import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

_DATABASE_URL = os.getenv(
    "TENANT_DB_URL",
    "postgresql+asyncpg://orchid:orchid@localhost:5432/orchid",
)

engine = create_async_engine(_DATABASE_URL, echo=False, pool_pre_ping=True)
AsyncSessionFactory: async_sessionmaker[AsyncSession] = async_sessionmaker(
    engine, expire_on_commit=False, class_=AsyncSession
)

_DDL_SESSIONS = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id   TEXT        PRIMARY KEY,
    candidate_id TEXT        NOT NULL,
    scenario_id  TEXT        NOT NULL,
    tenant_id    TEXT        NOT NULL DEFAULT 'default',
    state        TEXT        NOT NULL,
    started_at   TIMESTAMPTZ NOT NULL,
    ended_at     TIMESTAMPTZ
);
"""

_DDL_CANDIDATES = """
CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT        PRIMARY KEY,
    tenant_id    TEXT        NOT NULL,
    email        TEXT,
    name         TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

_DDL_API_KEYS = """
CREATE TABLE IF NOT EXISTS api_keys (
    key_id     TEXT PRIMARY KEY,
    tenant_id  TEXT NOT NULL,
    key_hash   TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

_DDL_WEBHOOKS = """
CREATE TABLE IF NOT EXISTS webhooks (
    webhook_id TEXT        PRIMARY KEY,
    tenant_id  TEXT        NOT NULL,
    url        TEXT        NOT NULL,
    active     BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

_DDL_FINGERPRINTS = """
CREATE TABLE IF NOT EXISTS fingerprints (
    session_id   TEXT        PRIMARY KEY,
    tenant_id    TEXT        NOT NULL,
    fingerprint  TEXT        NOT NULL,
    assembled_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

_DDL_CALIBRATION_RATINGS = """
CREATE TABLE IF NOT EXISTS calibration_ratings (
    tenant_id        TEXT        NOT NULL,
    set_version      TEXT        NOT NULL,
    rater_id         TEXT        NOT NULL,
    item_id          TEXT        NOT NULL,
    clarity          SMALLINT    NOT NULL CHECK (clarity BETWEEN 0 AND 10),
    specificity      SMALLINT    NOT NULL CHECK (specificity BETWEEN 0 AND 10),
    context_richness SMALLINT    NOT NULL CHECK (context_richness BETWEEN 0 AND 10),
    rated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, set_version, rater_id, item_id)
);
"""

# Sprint 15 (ADR-010). Voluntary self-identification, kept apart from candidates and never
# read by scoring — only by the fairness monitor (services/api/compliance_repository.py).
_DDL_CANDIDATE_SELF_ID = """
CREATE TABLE IF NOT EXISTS candidate_self_id (
    tenant_id      TEXT        NOT NULL,
    candidate_id   TEXT        NOT NULL,
    sex            TEXT,
    race_ethnicity TEXT,
    collected_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, candidate_id)
);
"""

_DDL_FAIRNESS_REPORTS = """
CREATE TABLE IF NOT EXISTS fairness_reports (
    report_id    TEXT        PRIMARY KEY,
    tenant_id    TEXT        NOT NULL,
    scenario_id  TEXT        NOT NULL,
    version      TEXT        NOT NULL,
    generated_at TIMESTAMPTZ NOT NULL,
    report       TEXT        NOT NULL
);
"""

_DDL_PSYCHOMETRIC_CALIBRATIONS = """
CREATE TABLE IF NOT EXISTS psychometric_calibrations (
    calibration_id TEXT        PRIMARY KEY,
    tenant_id      TEXT        NOT NULL,
    version        TEXT        NOT NULL,
    generated_at   TIMESTAMPTZ NOT NULL,
    report         TEXT        NOT NULL
);
"""

# Sprint 17 (ADR-013). Post-hire criterion data supplied by the client, read only by the
# validity study (never by scoring); purged with the candidate and the tenant.
_DDL_CRITERION_OUTCOMES = """
CREATE TABLE IF NOT EXISTS criterion_outcomes (
    tenant_id          TEXT             NOT NULL,
    candidate_id       TEXT             NOT NULL,
    measured_at        DATE             NOT NULL,
    months_since_hire  INTEGER          NOT NULL,
    performance_rating DOUBLE PRECISION,
    rating_scale_min   DOUBLE PRECISION NOT NULL,
    rating_scale_max   DOUBLE PRECISION NOT NULL,
    ramp_achieved      BOOLEAN,
    retained_12m       BOOLEAN,
    uploaded_at        TIMESTAMPTZ      NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, candidate_id, measured_at)
);
"""

_DDL_VALIDITY_STUDIES = """
CREATE TABLE IF NOT EXISTS validity_studies (
    tenant_id  TEXT        PRIMARY KEY,
    config     TEXT        NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
"""

_DDL_VALIDITY_REPORTS = """
CREATE TABLE IF NOT EXISTS validity_reports (
    report_id    TEXT        PRIMARY KEY,
    tenant_id    TEXT        NOT NULL,
    version      TEXT        NOT NULL,
    generated_at TIMESTAMPTZ NOT NULL,
    report       TEXT        NOT NULL
);
"""

# Sprint 26 (ADR-022). One row per form assignment (template → scenario). The record holds
# the eligibility of every form, the draw band and the seed, so the choice can be verified.
_DDL_FORM_ASSIGNMENTS = """
CREATE TABLE IF NOT EXISTS form_assignments (
    assignment_id TEXT        PRIMARY KEY,
    tenant_id     TEXT        NOT NULL,
    candidate_id  TEXT        NOT NULL,
    session_id    TEXT        NOT NULL,
    template_id   TEXT        NOT NULL,
    scenario_id   TEXT        NOT NULL,
    version       TEXT        NOT NULL,
    assigned_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    record        TEXT        NOT NULL
);
"""

_ALL_DDL = [
    _DDL_SESSIONS,
    _DDL_CANDIDATES,
    _DDL_API_KEYS,
    _DDL_WEBHOOKS,
    _DDL_FINGERPRINTS,
    _DDL_CALIBRATION_RATINGS,
    _DDL_CANDIDATE_SELF_ID,
    _DDL_FAIRNESS_REPORTS,
    _DDL_PSYCHOMETRIC_CALIBRATIONS,
    _DDL_CRITERION_OUTCOMES,
    _DDL_VALIDITY_STUDIES,
    _DDL_VALIDITY_REPORTS,
    _DDL_FORM_ASSIGNMENTS,
]


async def init_db() -> None:
    """Create all tables if they don't exist. Idempotent — safe to call on every startup."""
    async with engine.begin() as conn:
        for ddl in _ALL_DDL:
            await conn.execute(text(ddl))
