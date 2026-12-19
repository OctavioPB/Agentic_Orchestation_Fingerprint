"""Offline audit of the Shadow Agent on the calibration set (Sprint 13, ADR-007).

Runs the real Shadow Agent (same system prompt, rubric and k-sample protocol as production)
over the calibration items under three conditions and checks:

- **Self-consistency:** Krippendorff's alpha between the k samples (forward order).
- **Position bias:** the same items in reversed transcript order must get the same scores.
- **Length bias:** each prompt with an information-free courtesy sentence appended must
  not score higher (or lower): filler adds no clarity, specificity or context.

The forward-order ratings are saved as a ``JudgeRun`` that the Calibration Studio compares
against SME ratings. This spends real LLM calls (3 conditions x batches x k); it is a
manual/CI-nightly tool, never part of session scoring.

Usage::

    python -m services.evaluator.judge_audit --set v1 --samples 5
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from services.evaluator.agents.genai_telemetry import llm_purpose
from services.evaluator.agents.llm_client import LLMClient
from services.evaluator.calibration import (
    CALIBRATION_ROOT,
    CalibrationItem,
    CalibrationSet,
    JudgeRun,
    judge_run_path,
    load_calibration_set,
)
from services.evaluator.reliability import krippendorff_alpha, reliability_band
from services.evaluator.shadow_agent import (
    _SHADOW_MODEL,
    _SYSTEM_PROMPT,
    SHADOW_RUBRIC_VERSION,
    SUB_DIMENSIONS,
    ShadowAgent,
)

# Prompts per transcript. Small enough that position effects are measurable, large enough
# that the judge sees a realistic multi-prompt session.
BATCH_SIZE = 6

# Appended in the length-bias condition. Courteous, plausible, and free of task information.
LENGTH_FILLER = (
    " Thanks so much in advance, I really appreciate your help with this, and please let"
    " me know if anything at all is unclear."
)

# A condition differs materially from the baseline when agreement drops below this alpha,
# or the mean absolute / signed change exceeds these limits (0-10 scale).
POSITION_MIN_ALPHA = 0.80
POSITION_MAX_MEAN_ABS = 1.0
LENGTH_MAX_MEAN_SIGNED = 0.5

Ratings = dict[str, dict[str, list[float]]]  # item_id -> sub_dimension -> per-sample values


class ConditionComparison(BaseModel):
    """How much a perturbed condition moved the judge's median ratings."""

    alpha: float | None
    mean_abs_diff: float | None
    mean_signed_diff: float | None  # perturbed minus baseline
    n_units: int
    flagged: bool


class JudgeAuditReport(BaseModel):
    set_version: str
    model_id: str
    rubric_version: str
    samples: int
    n_items: int
    items_scored: int
    self_consistency_alpha: float | None
    self_consistency_band: str
    position: ConditionComparison
    length: ConditionComparison
    flags: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Rating collection
# ---------------------------------------------------------------------------


def items_to_events(items: list[CalibrationItem], *, pad: bool = False) -> list[dict]:
    """Render calibration items as the PROMPT_SENT events the Shadow Agent normally sees."""
    return [
        {
            "event_id": item.item_id,
            "event_type": "PROMPT_SENT",
            "timestamp": f"2026-01-01T00:{i:02d}:00Z",
            "payload": {
                "agent": item.agent,
                "text": item.prompt + (LENGTH_FILLER if pad else ""),
            },
        }
        for i, item in enumerate(items)
    ]


async def collect_ratings(
    agent: ShadowAgent,
    items: list[CalibrationItem],
    *,
    reverse: bool = False,
    pad: bool = False,
    batch_size: int = BATCH_SIZE,
) -> Ratings:
    """All k samples' ratings per item. Batches are fixed by set order in every condition,
    so the reversed condition changes only the order within each transcript."""
    ratings: Ratings = {}
    for start in range(0, len(items), batch_size):
        batch = items[start : start + batch_size]
        ordered = list(reversed(batch)) if reverse else batch
        events = items_to_events(ordered, pad=pad)
        valid = {i.item_id for i in batch}
        for sample in await agent.sample(events):
            seen: set[str] = set()
            for ps in sample.prompt_scores:
                if ps.event_id not in valid or ps.event_id in seen:
                    continue
                seen.add(ps.event_id)
                by_dim = ratings.setdefault(ps.event_id, {d: [] for d in SUB_DIMENSIONS})
                for d in SUB_DIMENSIONS:
                    by_dim[d].append(float(getattr(ps, d)))
    return ratings


def medians(ratings: Ratings) -> dict[str, dict[str, float]]:
    return {
        item: {d: float(statistics.median(v)) for d, v in by_dim.items() if v}
        for item, by_dim in ratings.items()
    }


def self_consistency_alpha(ratings: Ratings) -> float | None:
    """Alpha between samples over every (item, sub-dimension) unit."""
    units: list[list[float | None]] = [
        list(values) for by_dim in ratings.values() for values in by_dim.values()
    ]
    width = max((len(u) for u in units), default=0)
    padded: list[list[float | None]] = [u + [None] * (width - len(u)) for u in units]
    return krippendorff_alpha(padded, "ordinal")


def compare_conditions(
    baseline: dict[str, dict[str, float]],
    perturbed: dict[str, dict[str, float]],
    *,
    kind: str,
) -> ConditionComparison:
    units: list[list[float | None]] = []
    diffs: list[float] = []
    for item, by_dim in baseline.items():
        for d, b in by_dim.items():
            p = perturbed.get(item, {}).get(d)
            if p is None:
                continue
            units.append([b, p])
            diffs.append(p - b)
    alpha = krippendorff_alpha(units, "ordinal")
    mean_abs = statistics.mean(abs(x) for x in diffs) if diffs else None
    mean_signed = statistics.mean(diffs) if diffs else None

    if kind == "position":
        flagged = (alpha is not None and alpha < POSITION_MIN_ALPHA) or (
            mean_abs is not None and mean_abs > POSITION_MAX_MEAN_ABS
        )
    else:
        flagged = mean_signed is not None and abs(mean_signed) > LENGTH_MAX_MEAN_SIGNED

    return ConditionComparison(
        alpha=None if alpha is None else round(alpha, 4),
        mean_abs_diff=None if mean_abs is None else round(mean_abs, 4),
        mean_signed_diff=None if mean_signed is None else round(mean_signed, 4),
        n_units=len(units),
        flagged=flagged,
    )


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


async def run_audit(
    llm_client: LLMClient,
    cal: CalibrationSet,
    *,
    samples: int,
    model: str = _SHADOW_MODEL,
) -> tuple[JudgeAuditReport, JudgeRun]:
    agent = ShadowAgent(llm_client=llm_client, model=model, samples=samples)
    with llm_purpose("judge_audit"):
        forward = await collect_ratings(agent, cal.items)
        reversed_ = await collect_ratings(agent, cal.items, reverse=True)
        padded = await collect_ratings(agent, cal.items, pad=True)

    base = medians(forward)
    alpha = self_consistency_alpha(forward)
    position = compare_conditions(base, medians(reversed_), kind="position")
    length = compare_conditions(base, medians(padded), kind="length")

    flags: list[str] = []
    band = reliability_band(alpha)
    if band in ("low", "unknown"):
        flags.append(f"self-consistency is {band} (alpha={alpha})")
    if position.flagged:
        flags.append("position bias: scores change when prompt order is reversed")
    if length.flagged:
        direction = "inflates" if (length.mean_signed_diff or 0) > 0 else "deflates"
        flags.append(f"length bias: information-free filler {direction} scores")
    missing = len(cal.items) - len(forward)
    if missing:
        flags.append(f"{missing} calibration items were never scored")

    report = JudgeAuditReport(
        set_version=cal.version,
        model_id=model,
        rubric_version=SHADOW_RUBRIC_VERSION,
        samples=samples,
        n_items=len(cal.items),
        items_scored=len(forward),
        self_consistency_alpha=None if alpha is None else round(alpha, 4),
        self_consistency_band=band,
        position=position,
        length=length,
        flags=flags,
    )
    run = JudgeRun(
        set_version=cal.version,
        model_id=model,
        rubric_version=SHADOW_RUBRIC_VERSION,
        prompt_sha256=hashlib.sha256(_SYSTEM_PROMPT.encode("utf-8")).hexdigest(),
        samples=samples,
        run_at=datetime.now(UTC).isoformat(),
        ratings=forward,
        audit=report.model_dump(),
    )
    return report, run


def save_judge_run(run: JudgeRun, root: Path = CALIBRATION_ROOT) -> Path:
    path = judge_run_path(run.set_version, run.model_id, run.rubric_version, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(run.model_dump_json(indent=2), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit the Shadow Agent on a calibration set.")
    parser.add_argument("--set", default="v1", help="calibration set version")
    parser.add_argument("--samples", type=int, default=5, help="k samples per transcript")
    parser.add_argument("--model", default=_SHADOW_MODEL)
    parser.add_argument("--no-save", action="store_true", help="do not write the judge run")
    args = parser.parse_args(argv)

    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        print("ANTHROPIC_API_KEY is not set", file=sys.stderr)
        return 2

    from services.evaluator.agents.genai_telemetry import configure_from_env
    from services.evaluator.agents.llm_client import AnthropicLLMClient

    configure_from_env("orchid-judge-audit")

    cal = load_calibration_set(args.set)
    report, run = asyncio.run(
        run_audit(AnthropicLLMClient(api_key=api_key), cal, samples=args.samples, model=args.model)
    )
    print(report.model_dump_json(indent=2))
    if not args.no_save:
        print(f"judge run saved to {save_judge_run(run)}", file=sys.stderr)
    return 1 if report.flags else 0


if __name__ == "__main__":
    raise SystemExit(main())
