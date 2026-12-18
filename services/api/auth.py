"""JWT authentication and API key management for the orchid multi-tenant API."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import UTC, datetime, timedelta

import structlog
from fastapi import Header, HTTPException, status
from jose import JWTError, jwt

logger = structlog.get_logger(__name__)

_JWT_SECRET = os.getenv("API_SECRET_KEY", "dev-secret-change-in-prod")
_JWT_ALGORITHM = "HS256"
_JWT_EXPIRY_HOURS = int(os.getenv("JWT_EXPIRY_HOURS", "24"))


# ---------------------------------------------------------------------------
# Token creation & verification
# ---------------------------------------------------------------------------


def create_access_token(tenant_id: str) -> str:
    """Issue a signed JWT for the given tenant."""
    now = datetime.now(UTC)
    payload = {
        "sub": tenant_id,
        "iat": now,
        "exp": now + timedelta(hours=_JWT_EXPIRY_HOURS),
    }
    return jwt.encode(payload, _JWT_SECRET, algorithm=_JWT_ALGORITHM)


def verify_access_token(token: str) -> str:
    """Decode a JWT and return the tenant_id (sub claim).

    Raises HTTPException 401 on any verification failure.
    """
    try:
        payload = jwt.decode(token, _JWT_SECRET, algorithms=[_JWT_ALGORITHM])
        tenant_id: str | None = payload.get("sub")
        if not tenant_id:
            raise ValueError("missing sub claim")
        return tenant_id
    except JWTError as exc:
        logger.warning("jwt_verification_failed", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


# ---------------------------------------------------------------------------
# API key management
# ---------------------------------------------------------------------------


def hash_api_key(raw_key: str) -> str:
    """Return HMAC-SHA256 hex digest of the raw API key.

    Uses the JWT secret as the HMAC key so the hash is only reproducible
    server-side — equivalent security to bcrypt for this threat model,
    with O(1) verification instead of O(bcrypt_cost).
    """
    return hmac.new(
        _JWT_SECRET.encode(),
        raw_key.encode(),
        hashlib.sha256,
    ).hexdigest()


def generate_api_key() -> tuple[str, str]:
    """Generate a cryptographically random API key.

    Returns (raw_key, hashed_key). Store only the hash; give raw_key to the tenant.
    """
    raw = f"orchid_{secrets.token_urlsafe(32)}"
    return raw, hash_api_key(raw)


# ---------------------------------------------------------------------------
# FastAPI dependency
# ---------------------------------------------------------------------------


async def get_current_tenant(
    x_tenant_id: str = Header(..., alias="X-Tenant-ID"),
    authorization: str = Header(...),
) -> str:
    """Extract and validate the calling tenant.

    Requires:
      Authorization: Bearer <JWT>
      X-Tenant-ID: <tenant_id>

    The JWT sub claim must equal X-Tenant-ID.
    """
    if not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization header must use Bearer scheme",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = authorization.removeprefix("Bearer ")
    token_tenant = verify_access_token(token)
    if token_tenant != x_tenant_id:
        logger.warning(
            "tenant_mismatch",
            header_tenant=x_tenant_id,
            token_tenant=token_tenant,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="X-Tenant-ID does not match token subject",
        )
    return x_tenant_id


# ---------------------------------------------------------------------------
# Internal service credential (session lifecycle only)
# ---------------------------------------------------------------------------

SERVICE_KEY_ENV = "ORCHID_SERVICE_KEY"
_MIN_SERVICE_KEY_LEN = 32


def _service_key() -> str:
    """The configured orchestrator key, or "" when service access is disabled.

    Read at call time so rotation needs no code change. A key shorter than 32 characters
    is treated as unset: a guessable key would open every tenant's sessions.
    """
    key = os.getenv(SERVICE_KEY_ENV, "")
    if key and len(key) < _MIN_SERVICE_KEY_LEN:
        logger.error("service_key_too_short", min_length=_MIN_SERVICE_KEY_LEN)
        return ""
    return key


async def get_tenant_or_service(
    authorization: str | None = Header(None),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
    x_service_key: str | None = Header(None, alias="X-Service-Key"),
) -> str | None:
    """Authenticate a session-lifecycle call from a tenant or from the orchestrator.

    Returns the tenant id for a tenant caller (JWT + X-Tenant-ID, as get_current_tenant),
    or None for the orchestrator (Airflow), which presents ``X-Service-Key``. The
    orchestrator only knows session ids at teardown, so it cannot hold a tenant token; a
    separate key keeps it from needing the JWT secret or the admin key. Callers must
    scope what they return to ``None`` deliberately: it means "any tenant".
    """
    if x_service_key is not None:
        expected = _service_key()
        if expected and hmac.compare_digest(x_service_key.encode(), expected.encode()):
            return None
        logger.warning("service_key_rejected")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid service key"
        )
    if authorization is None or x_tenant_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization and X-Tenant-ID headers are required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return await get_current_tenant(x_tenant_id=x_tenant_id, authorization=authorization)
