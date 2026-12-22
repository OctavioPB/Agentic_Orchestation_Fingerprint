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

# Sprint 28. One row per Idempotency-Key a tenant sent to POST /sessions. ``response`` is
# NULL while the first request is still running. ``candidate_id`` is kept so the GDPR purge
# can find the row: the stored response names the candidate.
_DDL_IDEMPOTENCY_KEYS = """
CREATE TABLE IF NOT EXISTS idempotency_keys (
    tenant_id    TEXT        NOT NULL,
    idem_key     TEXT        NOT NULL,
    request_hash TEXT        NOT NULL,
    candidate_id TEXT        NOT NULL,
    session_id   TEXT,
    response     TEXT,
    created_at   TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, idem_key)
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
    _DDL_IDEMPOTENCY_KEYS,
]

# Sprint 28. Indexes for the queries the API runs on every request or on every session
# start. Only primary keys existed before. All are IF NOT EXISTS, so startup stays idempotent.
_INDEXES = [
    # Session list (newest first) and per-candidate history (retakes, GDPR export).
    "CREATE INDEX IF NOT EXISTS ix_sessions_tenant_started"
    " ON sessions (tenant_id, started_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_sessions_tenant_candidate ON sessions (tenant_id, candidate_id)",
    # Global exposure counts, read on every template session start (ADR-022).
    "CREATE INDEX IF NOT EXISTS ix_sessions_scenario ON sessions (scenario_id)",
    # One assignment per session; read by session id on every session page.
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_form_assignments_session"
    " ON form_assignments (session_id)",
    "CREATE INDEX IF NOT EXISTS ix_form_assignments_tenant_candidate"
    " ON form_assignments (tenant_id, candidate_id)",
    "CREATE INDEX IF NOT EXISTS ix_fingerprints_tenant ON fingerprints (tenant_id)",
    "CREATE INDEX IF NOT EXISTS ix_candidates_tenant ON candidates (tenant_id)",
    # Latest-report lookups.
    "CREATE INDEX IF NOT EXISTS ix_fairness_reports_latest"
    " ON fairness_reports (tenant_id, scenario_id, generated_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_psychometric_calibrations_latest"
    " ON psychometric_calibrations (tenant_id, generated_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_validity_reports_latest"
    " ON validity_reports (tenant_id, generated_at DESC)",
    # Sweep of expired idempotency keys.
    "CREATE INDEX IF NOT EXISTS ix_idempotency_keys_created ON idempotency_keys (created_at)",
]


async def init_db() -> None:
    """Create all tables if they don't exist. Idempotent — safe to call on every startup."""
    async with engine.begin() as conn:
        for ddl in [*_ALL_DDL, *_INDEXES]:
            await conn.execute(text(ddl))
