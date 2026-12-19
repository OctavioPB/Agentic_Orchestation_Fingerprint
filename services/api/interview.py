"""Interview Companion API (Sprint 20, feature F11, ADR-016).

* ``GET /sessions/{session_id}/interview-guide`` — the structured follow-up interview guide
  for a scored session (JSON, or ``?format=markdown``). Interviewer-facing; built after the
  session from the stored fingerprint, deterministically and without an LLM call.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from services.api.auth import get_current_tenant
from services.api.dependencies import get_db
from services.api.fingerprint_repository import get_fingerprint
from services.api.rate_limiter import check_rate_limit
from services.evaluator.fingerprint import OrchestraFingerprint
from services.evaluator.interview_guide import InterviewGuide, build_interview_guide

router = APIRouter(tags=["interview"])


@router.get("/sessions/{session_id}/interview-guide", response_model=InterviewGuide)
async def get_interview_guide(
    session_id: str,
    format: Literal["json", "markdown"] = Query("json"),  # noqa: A002
    tenant_id: str = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
) -> InterviewGuide | PlainTextResponse:
    """Core questions for every candidate plus follow-ups tied to this session's evidence."""
    check_rate_limit(tenant_id)
    stored = await get_fingerprint(db, session_id, tenant_id)
    if stored is None:
        raise HTTPException(status_code=404, detail=f"no fingerprint for {session_id!r}")
    guide = build_interview_guide(OrchestraFingerprint.model_validate(stored))
    if format == "markdown":
        return PlainTextResponse(guide.markdown, media_type="text/markdown")
    return guide
