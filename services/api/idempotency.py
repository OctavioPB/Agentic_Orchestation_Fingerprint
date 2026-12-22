"""Idempotency keys for POST /sessions (Sprint 28, ADR-023).

A client that retries ``POST /sessions`` after a timeout must not start a second session.
With a template that would also cost the candidate a form: the second assignment counts as
a form already taken, so a later retake has one fewer form to draw from (ADR-022).

The client sends ``Idempotency-Key``. The first request with a key claims it, creates the
session and stores the response. A repeat with the same key and the same body gets the
stored response back. Keys are scoped to the tenant and expire after 24 hours.

Outcomes of :func:`claim`:

- ``Claimed``: this request owns the key. It must call :func:`complete` or :func:`release`.
- ``Replay``: the key already finished; return the stored response.
- ``InProgress``: another request with this key is still running (HTTP 409).
- ``Mismatch``: the key was used with a different body (HTTP 422).

The claim is a single ``INSERT … ON CONFLICT DO NOTHING``, so two concurrent requests with
one key cannot both win. Errors are not stored: a failed request releases its key, and the
client may retry with the same key once the cause (for example no eligible form) is gone.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

HEADER = "Idempotency-Key"
KEY_TTL = timedelta(hours=24)
# A claim with no response this old belongs to a request that died (process crash). The
# key is reclaimed. Far above the time POST /sessions takes, which is milliseconds.
ABANDONED_AFTER = timedelta(minutes=5)
# Printable ASCII without spaces, as in the IETF Idempotency-Key draft's usual practice.
_KEY_RE = re.compile(r"^[\x21-\x7e]{1,255}$")


def valid_key(key: str) -> bool:
    return bool(_KEY_RE.match(key))


def request_hash(body: BaseModel) -> str:
    """Fingerprint of the request body. Field order is fixed by the model, so it is stable."""
    return hashlib.sha256(body.model_dump_json().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Claimed:
    pass


@dataclass(frozen=True)
class Replay:
    response: str  # JSON of the stored SessionResponse


@dataclass(frozen=True)
class InProgress:
    pass


@dataclass(frozen=True)
class Mismatch:
    pass


ClaimResult = Claimed | Replay | InProgress | Mismatch


async def claim(
    db: AsyncSession,
    *,
    tenant_id: str,
    key: str,
    req_hash: str,
    candidate_id: str,
    now: datetime | None = None,
) -> ClaimResult:
    now = now or datetime.now(UTC)
    # Expired keys (any tenant) and an abandoned claim on this key are removed first.
    await db.execute(
        text(
            "DELETE FROM idempotency_keys WHERE created_at < :expired"
            " OR (tenant_id = :tid AND idem_key = :key AND response IS NULL"
            " AND created_at < :abandoned)"
        ),
        {
            "expired": now - KEY_TTL,
            "abandoned": now - ABANDONED_AFTER,
            "tid": tenant_id,
            "key": key,
        },
    )
    won = (
        await db.execute(
            text(
                "INSERT INTO idempotency_keys"
                " (tenant_id, idem_key, request_hash, candidate_id, created_at)"
                " VALUES (:tid, :key, :hash, :cid, :now)"
                " ON CONFLICT (tenant_id, idem_key) DO NOTHING RETURNING idem_key"
            ),
            {"tid": tenant_id, "key": key, "hash": req_hash, "cid": candidate_id, "now": now},
        )
    ).fetchone()
    await db.commit()
    if won is not None:
        return Claimed()
    row = (
        await db.execute(
            text(
                "SELECT request_hash, response FROM idempotency_keys"
                " WHERE tenant_id = :tid AND idem_key = :key"
            ),
            {"tid": tenant_id, "key": key},
        )
    ).fetchone()
    if row is None:
        # The holder released the key between our insert and this read: it failed, so this
        # request reports in-progress and the client's next retry claims the key.
        return InProgress()
    stored_hash, response = row[0], row[1]
    if stored_hash != req_hash:
        return Mismatch()
    if response is None:
        return InProgress()
    return Replay(response=response)


async def complete(
    db: AsyncSession, *, tenant_id: str, key: str, session_id: str, response: str
) -> None:
    await db.execute(
        text(
            "UPDATE idempotency_keys SET session_id = :sid, response = :resp"
            " WHERE tenant_id = :tid AND idem_key = :key"
        ),
        {"sid": session_id, "resp": response, "tid": tenant_id, "key": key},
    )
    await db.commit()


async def release(db: AsyncSession, *, tenant_id: str, key: str) -> None:
    """Drop an unfinished claim so the client can retry with the same key."""
    await db.execute(
        text(
            "DELETE FROM idempotency_keys"
            " WHERE tenant_id = :tid AND idem_key = :key AND response IS NULL"
        ),
        {"tid": tenant_id, "key": key},
    )
    await db.commit()
