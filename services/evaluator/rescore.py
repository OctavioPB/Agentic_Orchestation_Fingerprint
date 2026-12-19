"""Re-score a historical session offline from its event log and scoring cassette.

Sprint 15 (RESEARCH.md 5.2, ADR-010). Runs the *current* scoring code on a stored session,
serving the Shadow Agent and report-writer calls from the session's ``scoring`` cassette,
so a scoring change is measured on the same judge outputs, with no API cost:

    python -m services.evaluator.rescore SESSION.json [--old FINGERPRINT.json]

* Strict replay: if the current code sends a Shadow Agent request the cassette never saw
  (a changed Shadow prompt, a different sample count), the run stops with
  ``CassetteMissError``. Pass ``--live-fallback`` only when new judge calls are intended
  (they cost money).
* The narrative report is not scoring: its prompt contains the scores, so any scoring
  change alters it. A report the cassette cannot serve is replaced by a notice
  (``report_regenerated=False``, no ``report_grounding``) instead of stopping the run;
  ``--live-fallback`` regenerates it. The optional report reviewer (ADR-015) is treated
  the same way: a review the cassette cannot serve is skipped, never re-run silently.
* Embedding-based style matching needs Qdrant; without it the style comes from the
  Shadow Agent, as in ``assemble_fingerprint`` when no vectors exist.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from services.evaluator.agents.cassette import (
    Cassette,
    CassetteMissError,
    FileCassetteStore,
    ReplayLLMClient,
)
from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.evaluator.fingerprint import OrchestraFingerprint

SCORING_CHANNEL = "scoring"


class _NoVectors:
    """Stand-in for QdrantStore when re-scoring offline."""

    async def get_session_vectors(self, session_id: str) -> list:  # type: ignore[type-arg]
        return []


REPORT_NOT_REGENERATED = (
    "_The narrative report was not regenerated during offline re-scoring: the scores "
    "changed, so the recorded report no longer applies. Re-run with --live-fallback to "
    "regenerate it._"
)


class _RescoreClient(LLMClient):
    """Strict replay, except for the narrative report and its optional review.

    A report request the cassette cannot serve gets a notice; a review request gets an
    unparseable reply, which the grounding check records as ``reviewer="failed"``.
    """

    def __init__(self, replay: ReplayLLMClient) -> None:
        from services.evaluator.fingerprint_assembler import (  # noqa: PLC0415
            _REPORT_SYSTEM_PROMPT,
        )
        from services.evaluator.report_grounding import (  # noqa: PLC0415
            REVIEWER_SYSTEM_PROMPT,
        )

        self._replay = replay
        self._report_prompt = _REPORT_SYSTEM_PROMPT
        self._reviewer_prompt = REVIEWER_SYSTEM_PROMPT
        self.report_regenerated = True

    async def acomplete(
        self,
        messages: list[dict[str, str]],
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> LLMResponse:
        try:
            return await self._replay.acomplete(
                messages, model=model, max_tokens=max_tokens, temperature=temperature
            )
        except CassetteMissError:
            system = messages[0].get("content") if messages else None
            if system == self._reviewer_prompt:
                return LLMResponse(
                    content="", model=model, latency_ms=0, prompt_tokens=0, completion_tokens=0
                )
            if system != self._report_prompt:
                raise
            self.report_regenerated = False
            return LLMResponse(
                content=REPORT_NOT_REGENERATED,
                model=model,
                latency_ms=0,
                prompt_tokens=0,
                completion_tokens=0,
            )


@dataclass
class RescoreResult:
    fingerprint: OrchestraFingerprint
    replay_hits: int
    replay_misses: int
    unused_recordings: int
    report_regenerated: bool = True
    score_changes: dict[str, tuple[float | None, float | None]] = field(default_factory=dict)


def score_changes(
    old: OrchestraFingerprint, new: OrchestraFingerprint
) -> dict[str, tuple[float | None, float | None]]:
    out: dict[str, tuple[float | None, float | None]] = {}
    for key, new_val in new.scores.model_dump().items():
        old_val = getattr(old.scores, key, None)
        if old_val != new_val:
            out[key] = (old_val, new_val)
    return out


async def rescore_session(
    session_data: dict,  # type: ignore[type-arg]
    cassette: Cassette,
    *,
    old: OrchestraFingerprint | None = None,
    live_fallback: LLMClient | None = None,
    qdrant_store: object | None = None,
) -> RescoreResult:
    from services.evaluator.fingerprint_assembler import assemble_fingerprint  # noqa: PLC0415

    replay = ReplayLLMClient(cassette.channel(SCORING_CHANNEL), fallback=live_fallback)
    client = _RescoreClient(replay)
    fp = await assemble_fingerprint(
        session_data=session_data,
        llm_client=client,
        embedding_client=None,  # type: ignore[arg-type]  # unused with skip_etl
        qdrant_store=qdrant_store or _NoVectors(),  # type: ignore[arg-type]
        skip_etl=True,
    )
    if not client.report_regenerated:
        # The grounding check would turn the notice into an evidence summary; keep the
        # notice so it is obvious the narrative was not re-run.
        fp = fp.model_copy(
            update={"report_markdown": REPORT_NOT_REGENERATED, "report_grounding": None}
        )
    return RescoreResult(
        fingerprint=fp,
        replay_hits=replay.hits,
        replay_misses=replay.misses,
        unused_recordings=replay.unused,
        report_regenerated=client.report_regenerated,
        score_changes=score_changes(old, fp) if old else {},
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("session", type=Path, help="session JSON (events + metadata)")
    ap.add_argument("--old", type=Path, help="previous fingerprint JSON to diff against")
    ap.add_argument("--cassette-dir", type=Path, default=None)
    ap.add_argument(
        "--live-fallback",
        action="store_true",
        help="call the real Shadow model on cassette misses (costs money)",
    )
    args = ap.parse_args(argv)

    session_data = json.loads(args.session.read_text(encoding="utf-8"))
    session_id = session_data["session_id"]
    cassette = FileCassetteStore(args.cassette_dir).load(session_id)
    old = (
        OrchestraFingerprint.model_validate_json(args.old.read_text(encoding="utf-8"))
        if args.old
        else None
    )
    fallback = None
    if args.live_fallback:
        import os  # noqa: PLC0415

        from services.evaluator.agents.llm_client import AnthropicLLMClient  # noqa: PLC0415

        fallback = AnthropicLLMClient(api_key=os.environ["ANTHROPIC_API_KEY"])
    result = asyncio.run(rescore_session(session_data, cassette, old=old, live_fallback=fallback))
    json.dump(
        {
            "session_id": session_id,
            "scoring_version": result.fingerprint.provenance.scoring_version
            if result.fingerprint.provenance
            else None,
            "replay": {
                "hits": result.replay_hits,
                "misses": result.replay_misses,
                "unused": result.unused_recordings,
            },
            "report_regenerated": result.report_regenerated,
            "score_changes": result.score_changes,
            "fingerprint": json.loads(result.fingerprint.model_dump_json()),
        },
        sys.stdout,
        indent=1,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
