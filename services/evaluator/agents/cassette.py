"""LLM call record/replay ("cassettes") — Sprint 15, RESEARCH.md 5.2, ADR-010.

Every LLM call a session makes (sub-agents during the session, the Shadow Agent and the
report writer during scoring) can be recorded as request → response pairs in a
per-session cassette. Replaying the cassette reproduces the calls without the network:

* **Audit.** Replay the sub-agent conversation through the same ``SubAgent`` and
  ``FaultInjector`` to reproduce exactly what the candidate saw.
* **Re-scoring.** Re-run scoring on historical sessions with the recorded Shadow Agent
  responses, so a scoring-code change is measured without new judge noise or cost.

Both wrappers implement ``LLMClient``, so business code is unchanged (CLAUDE.md: all LLM
calls go through the abstraction). Recording never alters the response and never fails
the call: a storage error is logged and the live response is returned (Rule 7 logging
stays in the wrapped client). Replay is strict by default: an unrecorded request raises
``CassetteMissError`` instead of calling a model.

Cassettes contain candidate prompts, so they are personal data: they live with the
session and are deleted by the candidate purge (``FileCassetteStore.delete``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel, Field

from services.evaluator.agents.llm_client import LLMClient, LLMResponse

logger = structlog.get_logger(__name__)

CASSETTE_VERSION = "cassette-1"
DEFAULT_CASSETTE_DIR = Path(
    os.getenv("ORCHID_CASSETTE_DIR", str(Path(__file__).parents[3] / "data" / "cassettes"))
)
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class CassetteMissError(LookupError):
    """Replay was asked for a request that the cassette does not contain."""


def request_key(
    messages: list[dict[str, str]], model: str, max_tokens: int, temperature: float
) -> str:
    """Stable hash of everything that determines an LLM request."""
    canonical = json.dumps(
        {
            "messages": messages,
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CassetteEntry(BaseModel):
    version: str = CASSETTE_VERSION
    session_id: str
    channel: str  # "DELTA" / "NOVA" / "ECHO" / "scoring"
    seq: int
    key: str
    request: dict[str, Any]
    response: dict[str, Any]
    recorded_at: datetime

    def to_llm_response(self) -> LLMResponse:
        return LLMResponse(**self.response)


class Cassette(BaseModel):
    session_id: str
    entries: list[CassetteEntry] = Field(default_factory=list)

    def channel(self, name: str) -> Cassette:
        return Cassette(
            session_id=self.session_id, entries=[e for e in self.entries if e.channel == name]
        )


class FileCassetteStore:
    """One JSON-lines file per session and channel: ``<root>/<session_id>/<channel>.jsonl``.

    Appends are line-atomic in practice for these small lines; one process writes a
    session's channel at a time (one SubAgent per session × agent).
    """

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root or DEFAULT_CASSETTE_DIR)

    def _dir(self, session_id: str) -> Path:
        if not _SAFE_ID.match(session_id):
            raise ValueError(f"unsafe session id for a cassette path: {session_id!r}")
        return self.root / session_id

    def append(self, entry: CassetteEntry) -> None:
        if not _SAFE_ID.match(entry.channel):
            raise ValueError(f"unsafe channel name: {entry.channel!r}")
        d = self._dir(entry.session_id)
        d.mkdir(parents=True, exist_ok=True)
        with (d / f"{entry.channel}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(entry.model_dump_json() + "\n")

    def next_seq(self, session_id: str, channel: str) -> int:
        path = self._dir(session_id) / f"{channel}.jsonl"
        if not path.exists():
            return 0
        with path.open(encoding="utf-8") as fh:
            return sum(1 for line in fh if line.strip())

    def load(self, session_id: str) -> Cassette:
        d = self._dir(session_id)
        entries: list[CassetteEntry] = []
        if d.exists():
            for path in sorted(d.glob("*.jsonl")):
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        entries.append(CassetteEntry.model_validate_json(line))
        entries.sort(key=lambda e: (e.channel, e.seq))
        return Cassette(session_id=session_id, entries=entries)

    def delete(self, session_id: str) -> int:
        """Remove a session's cassettes (candidate purge). Returns files removed."""
        d = self._dir(session_id)
        if not d.exists():
            return 0
        removed = 0
        for path in d.glob("*.jsonl"):
            path.unlink()
            removed += 1
        d.rmdir()
        return removed


class RecordingLLMClient(LLMClient):
    """Pass-through client that appends every request/response to a cassette."""

    def __init__(
        self, inner: LLMClient, store: FileCassetteStore, session_id: str, channel: str
    ) -> None:
        self._inner = inner
        self._store = store
        self._session_id = session_id
        self._channel = channel
        self._seq: int | None = None

    async def acomplete(
        self,
        messages: list[dict[str, str]],
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> LLMResponse:
        response = await self._inner.acomplete(
            messages, model=model, max_tokens=max_tokens, temperature=temperature
        )
        try:
            if self._seq is None:
                self._seq = self._store.next_seq(self._session_id, self._channel)
            self._store.append(
                CassetteEntry(
                    session_id=self._session_id,
                    channel=self._channel,
                    seq=self._seq,
                    key=request_key(messages, model, max_tokens, temperature),
                    request={
                        "messages": messages,
                        "model": model,
                        "max_tokens": max_tokens,
                        "temperature": temperature,
                    },
                    response={
                        "content": response.content,
                        "model": response.model,
                        "latency_ms": response.latency_ms,
                        "prompt_tokens": response.prompt_tokens,
                        "completion_tokens": response.completion_tokens,
                    },
                    recorded_at=datetime.now(UTC),
                )
            )
            self._seq += 1
        except Exception as exc:  # noqa: BLE001 — recording must never break a session
            logger.warning(
                "cassette_record_failed",
                session_id=self._session_id,
                channel=self._channel,
                error=str(exc),
            )
        return response


class ReplayLLMClient(LLMClient):
    """Serve recorded responses for identical requests, in recorded order; no network.

    Identical requests (same key) are served first-in first-out, so a conversation that
    asks the same thing twice gets both recorded answers in order.
    """

    def __init__(self, cassette: Cassette, *, fallback: LLMClient | None = None) -> None:
        self._queues: dict[str, deque[CassetteEntry]] = defaultdict(deque)
        for e in sorted(cassette.entries, key=lambda e: (e.channel, e.seq)):
            self._queues[e.key].append(e)
        self._fallback = fallback
        self.hits = 0
        self.misses = 0

    @property
    def unused(self) -> int:
        return sum(len(q) for q in self._queues.values())

    async def acomplete(
        self,
        messages: list[dict[str, str]],
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> LLMResponse:
        key = request_key(messages, model, max_tokens, temperature)
        queue = self._queues.get(key)
        if queue:
            self.hits += 1
            entry = queue.popleft()
            logger.info("llm_replayed", channel=entry.channel, seq=entry.seq, model=model)
            return entry.to_llm_response()
        self.misses += 1
        if self._fallback is None:
            raise CassetteMissError(f"no recorded response for request {key[:12]} (model {model})")
        logger.warning("cassette_miss_live_fallback", model=model)
        return await self._fallback.acomplete(
            messages, model=model, max_tokens=max_tokens, temperature=temperature
        )
