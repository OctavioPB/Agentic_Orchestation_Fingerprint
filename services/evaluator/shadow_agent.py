"""Shadow Agent — evaluates candidate orchestration behaviour.

The Shadow Agent is read-only: it observes and scores. It NEVER sends
messages to candidates or sub-agents during an active session (CLAUDE.md Rule 2).

It receives a structured transcript of PROMPT_SENT and CORRECTION_ISSUED events
only — never AGENT_RESPONSE, since the Shadow Agent evaluates the human's
instructions, not the AI's output.

Reliability protocol (Sprint 13, ADR-007):
- The judge is sampled ``samples`` times (default 5, env ``ORCHID_SHADOW_SAMPLES``) on the
  same transcript; each prompt's sub-scores are the per-sub-dimension median.
- Agreement between samples (Krippendorff's alpha, ordinal) is reported as
  ``JudgeReliability`` so a noisy evaluation is visible instead of silently averaged.
- The rubric is behaviourally anchored (BARS) and versioned under ``data/rubrics/shadow``.
- Scores for event ids that are not PROMPT_SENT events of this transcript are discarded.
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
from collections import Counter
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, Field

from services.evaluator.agents.cassette import CassetteMissError
from services.evaluator.agents.genai_telemetry import llm_purpose
from services.evaluator.agents.llm_client import LLMClient
from services.evaluator.fingerprint import JudgeReliability
from services.evaluator.reliability import krippendorff_alpha, reliability_band

logger = structlog.get_logger(__name__)

_SHADOW_MODEL = "claude-sonnet-4-6"

SHADOW_RUBRIC_VERSION = "bars-v1"
_RUBRIC_PATH = (
    Path(__file__).resolve().parents[2]
    / "data"
    / "rubrics"
    / "shadow"
    / "prompt_quality_bars_v1.md"
)

_DEFAULT_SAMPLES = 5
SUB_DIMENSIONS: tuple[str, ...] = ("clarity", "specificity", "context_richness")

_StyleCluster = Literal["architect", "executor", "debugger", "delegator"]


def default_samples() -> int:
    """k for the self-consistency protocol; ``ORCHID_SHADOW_SAMPLES`` overrides (min 1)."""
    raw = os.getenv("ORCHID_SHADOW_SAMPLES", "")
    try:
        return max(1, int(raw)) if raw else _DEFAULT_SAMPLES
    except ValueError:
        return _DEFAULT_SAMPLES


# ---------------------------------------------------------------------------
# Output models
# ---------------------------------------------------------------------------


class PromptScore(BaseModel):
    event_id: str
    # Medians across judge samples, so half points are possible when samples are even.
    clarity: float = Field(ge=0, le=10)
    specificity: float = Field(ge=0, le=10)
    context_richness: float = Field(ge=0, le=10)
    rationale: str = ""
    n_samples: int = 1
    # Widest max-min range across the three sub-dimensions between samples (0 = unanimous).
    spread: float = 0.0
    # Each sample's mean of the three sub-scores (0-10); feeds the hierarchical bootstrap.
    sample_means: list[float] = Field(default_factory=list)

    @property
    def mean_score(self) -> float:
        return (self.clarity + self.specificity + self.context_richness) / 3.0


class ShadowAgentResult(BaseModel):
    prompt_scores: list[PromptScore] = Field(default_factory=list)
    reasoning_trace: list[str] = Field(default_factory=list)
    style_cluster: _StyleCluster | None = None
    style_narrative: str = ""
    judge_reliability: JudgeReliability | None = None


# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

_BASE_PROMPT = """\
You are the Shadow Agent — an expert evaluator of AI orchestration behaviour.
You observe structured session transcripts of human candidates leading AI sub-agents
to resolve real engineering incidents.

Your sole inputs are PROMPT_SENT events (candidate instructions to sub-agents) and
CORRECTION_ISSUED events (candidate corrections of sub-agent mistakes).
You never see agent responses, code outputs, or the final state of the codebase.

YOUR JOB:
1. Score each PROMPT_SENT event on three dimensions (each 0–10), using the anchored
   rating scale below:
   - clarity: Is the instruction unambiguous? Could a junior engineer follow it without guessing?
   - specificity: Does it constrain scope precisely? Vague requests lose points.
   - context_richness: Does it include relevant file names, error messages, or prior state?

2. Reconstruct the candidate's reasoning trace: a chronological list of 4–8 short
   sentences describing what the candidate was thinking as they led the team.

3. Classify the candidate's orchestration style into exactly one of:
   - architect: decomposes first, specifies interfaces, delegates implementation
   - executor: action-first, tight iterations, corrects post-hoc
   - debugger: root-cause before fixing, methodical, observability-focused
   - delegator: high trust, broad delegation, monitors for correction signals

4. Write a 2–4 sentence style_narrative describing the candidate's approach.

{rubric}

HARD RULES:
- Never comment on code correctness, syntax, or whether the candidate's technical
  decisions were right or wrong. You evaluate HOW they led, not WHAT they built.
- Do not penalise a candidate for not knowing a technical answer — only evaluate
  the quality of their instructions and corrections.
- Scoring is independent: each PROMPT_SENT is scored on its own merits, regardless of
  its position in the transcript or the scores you gave to other prompts.
- Score only PROMPT_SENT events, using their exact event_id. Never score CORRECTION_ISSUED.
- A CORRECTION_ISSUED event signals good oversight — treat it positively in your
  reasoning trace even if the original prompt was unclear.

RESPONSE FORMAT:
Return ONLY a JSON object with this exact schema (no markdown, no preamble):
{
  "prompt_scores": [
    {
      "event_id": "<string>",
      "clarity": <int 0-10>,
      "specificity": <int 0-10>,
      "context_richness": <int 0-10>,
      "rationale": "<one sentence explaining the scores>"
    }
  ],
  "reasoning_trace": ["<sentence 1>", "<sentence 2>", ...],
  "style_cluster": "<architect|executor|debugger|delegator>",
  "style_narrative": "<2-4 sentence narrative>"
}
"""

_SYSTEM_PROMPT = _BASE_PROMPT.replace(
    "{rubric}", _RUBRIC_PATH.read_text(encoding="utf-8").strip()
)

# ---------------------------------------------------------------------------
# Shadow Agent
# ---------------------------------------------------------------------------


class ShadowAgent:
    """Evaluates one session transcript via Claude. Read-only by contract."""

    def __init__(
        self,
        llm_client: LLMClient,
        model: str = _SHADOW_MODEL,
        samples: int | None = None,
    ) -> None:
        self._client = llm_client
        self._model = model
        self._samples = samples if samples is not None else default_samples()
        if self._samples < 1:
            raise ValueError("samples must be >= 1")

    @property
    def samples(self) -> int:
        return self._samples

    @property
    def model(self) -> str:
        return self._model

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def evaluate(self, events: list[dict]) -> ShadowAgentResult:
        """Run the k-sample Shadow Agent evaluation on a list of telemetry events.

        Only PROMPT_SENT and CORRECTION_ISSUED events are passed to the LLM. Samples run
        concurrently; a sample that errors or returns unparseable output is dropped and
        counted in ``JudgeReliability.samples_used``.
        """
        transcript_events = self._build_transcript(events)
        if not transcript_events:
            logger.warning("shadow_agent_empty_transcript")
            return ShadowAgentResult()

        parsed = await self.sample(events)
        aggregated = aggregate_samples(
            parsed,
            prompt_ids=self.prompt_ids(events),
            model_id=self._model,
            samples_requested=self._samples,
        )
        logger.info(
            "shadow_agent_evaluation_complete",
            samples_requested=self._samples,
            samples_used=len(parsed),
            transcript_events=len(transcript_events),
            judge_alpha=(
                aggregated.judge_reliability.alpha_ordinal
                if aggregated.judge_reliability
                else None
            ),
        )
        return aggregated

    async def sample(self, events: list[dict]) -> list[ShadowAgentResult]:
        """The raw, unaggregated judge samples (failed or unparseable ones omitted)."""
        transcript_events = self._build_transcript(events)
        if not transcript_events:
            return []
        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": self._format_transcript(transcript_events)},
        ]
        # No temperature is passed: the Anthropic client does not forward sampling
        # parameters (newer API versions reject them), so samples use the model's default
        # sampling — which is what self-consistency needs.
        with llm_purpose("shadow_judge", override=False):
            outcomes = await asyncio.gather(
                *(
                    self._client.acomplete(messages=messages, model=self._model,
                                           max_tokens=4096)
                    for _ in range(self._samples)
                ),
                return_exceptions=True,
            )
        parsed: list[ShadowAgentResult] = []
        for i, outcome in enumerate(outcomes):
            # A replay miss is not a failed sample: the judge input changed, and dropping it
            # would silently re-score without the judge (ADR-010, strict replay).
            if isinstance(outcome, CassetteMissError):
                raise outcome
            if isinstance(outcome, BaseException):
                logger.warning("shadow_agent_sample_failed", sample=i, error=str(outcome))
                continue
            logger.info(
                "shadow_agent_sample_complete",
                sample=i,
                model_version=outcome.model,
                latency_ms=outcome.latency_ms,
                token_count=outcome.total_tokens,
            )
            result = self._parse_sample(outcome.content)
            if result is not None:
                parsed.append(result)
        return parsed

    @staticmethod
    def prompt_ids(events: list[dict]) -> list[str]:
        """Event ids of the PROMPT_SENT events, in transcript order (the only scorable ids)."""
        return [str(e.get("event_id", "")) for e in events if e.get("event_type") == "PROMPT_SENT"]

    # ------------------------------------------------------------------
    # Transcript construction (pure — testable without LLM)
    # ------------------------------------------------------------------

    @staticmethod
    def build_transcript(events: list[dict]) -> list[dict]:
        """Return only PROMPT_SENT and CORRECTION_ISSUED events, in order."""
        return ShadowAgent._build_transcript(events)

    @staticmethod
    def _build_transcript(events: list[dict]) -> list[dict]:
        keep = {"PROMPT_SENT", "CORRECTION_ISSUED"}
        return [e for e in events if e.get("event_type") in keep]

    @staticmethod
    def _format_transcript(events: list[dict]) -> str:
        lines: list[str] = ["SESSION TRANSCRIPT", "=" * 40]
        for e in events:
            etype = e.get("event_type", "")
            eid = e.get("event_id", "")
            ts = e.get("timestamp", "")
            payload = e.get("payload", {})

            if etype == "PROMPT_SENT":
                agent = payload.get("agent", "?")
                text = payload.get("text", "")
                lines.append(f"\n[{ts}] PROMPT_SENT (event_id={eid}) → {agent}")
                lines.append(f"  {text}")

            elif etype == "CORRECTION_ISSUED":
                agent = payload.get("agent", "?")
                correction = payload.get("correction_text", "")
                error_type = payload.get("error_type", "")
                header = (
                    f"\n[{ts}] CORRECTION_ISSUED (event_id={eid})"
                    f" → {agent} [error_type={error_type}]"
                )
                lines.append(header)
                lines.append(f"  {correction}")

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Response parsing
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_sample(content: str) -> ShadowAgentResult | None:
        """Parse one judge reply; None when it is not valid JSON in the expected schema."""
        content = content.strip()
        if content.startswith("```"):
            content = content.split("```")[1]
            if content.startswith("json"):
                content = content[4:]
        try:
            data = json.loads(content)
            prompt_scores = [PromptScore(**ps) for ps in data.get("prompt_scores", [])]
            return ShadowAgentResult(
                prompt_scores=prompt_scores,
                reasoning_trace=data.get("reasoning_trace", []),
                style_cluster=data.get("style_cluster"),
                style_narrative=data.get("style_narrative", ""),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("shadow_agent_parse_error", error=str(exc), raw=content[:200])
            return None

    @staticmethod
    def _parse_response(content: str) -> ShadowAgentResult:
        """Single-reply parse kept for callers that do not sample; empty result on failure."""
        return ShadowAgent._parse_sample(content) or ShadowAgentResult()


# ---------------------------------------------------------------------------
# Sample aggregation (pure)
# ---------------------------------------------------------------------------


def aggregate_samples(
    samples: list[ShadowAgentResult],
    *,
    prompt_ids: list[str],
    model_id: str,
    samples_requested: int,
) -> ShadowAgentResult:
    """Combine k judge samples into one result plus its self-consistency statistics.

    - Each prompt's sub-scores are the median across the samples that scored it.
    - Prompts absent from every sample are left unscored (never imputed).
    - Ids that are not PROMPT_SENT events of the transcript are discarded.
    - Style is a majority vote (ties go to the earliest sample); the trace and narrative
      come from the first sample that voted for the winning style.
    """
    valid_ids = set(prompt_ids)
    # per_sample[i][event_id] -> that sample's score for the prompt (first occurrence wins)
    per_sample: list[dict[str, PromptScore]] = []
    for s in samples:
        by_id: dict[str, PromptScore] = {}
        for ps in s.prompt_scores:
            if ps.event_id in valid_ids and ps.event_id not in by_id:
                by_id[ps.event_id] = ps
        per_sample.append(by_id)

    prompt_scores: list[PromptScore] = []
    units: list[list[float | None]] = []
    spreads: list[float] = []
    for pid in prompt_ids:
        scored = [by_id[pid] for by_id in per_sample if pid in by_id]
        if not scored:
            continue
        medians = {
            d: float(statistics.median(getattr(ps, d) for ps in scored)) for d in SUB_DIMENSIONS
        }
        spread = max(
            max(getattr(ps, d) for ps in scored) - min(getattr(ps, d) for ps in scored)
            for d in SUB_DIMENSIONS
        )
        spreads.append(float(spread))
        prompt_scores.append(
            PromptScore(
                event_id=pid,
                **medians,
                rationale=next((ps.rationale for ps in scored if ps.rationale), ""),
                n_samples=len(scored),
                spread=float(spread),
                sample_means=[ps.mean_score for ps in scored],
            )
        )
        for d in SUB_DIMENSIONS:
            units.append(
                [float(getattr(by_id[pid], d)) if pid in by_id else None for by_id in per_sample]
            )

    styles = [s.style_cluster for s in samples if s.style_cluster is not None]
    style: _StyleCluster | None = None
    style_agreement: float | None = None
    if styles:
        counts = Counter(styles)
        top = max(counts.values())
        style = next(st for st in styles if counts[st] == top)
        style_agreement = round(top / len(styles), 4)

    narrator = next(
        (s for s in samples if s.style_cluster == style), samples[0] if samples else None
    )

    # Always reported, even when every sample failed, so a broken judge run is visible.
    alpha = krippendorff_alpha(units, "ordinal") if len(samples) >= 2 else None
    reliability = JudgeReliability(
        model_id=model_id,
        rubric_version=SHADOW_RUBRIC_VERSION,
        samples_requested=samples_requested,
        samples_used=len(samples),
        n_units=len(units),
        alpha_ordinal=None if alpha is None else round(alpha, 4),
        band=reliability_band(alpha),
        mean_spread=round(statistics.mean(spreads), 4) if spreads else None,
        style_agreement=style_agreement,
    )

    return ShadowAgentResult(
        prompt_scores=prompt_scores,
        reasoning_trace=narrator.reasoning_trace if narrator else [],
        style_cluster=style,
        style_narrative=narrator.style_narrative if narrator else "",
        judge_reliability=reliability,
    )
