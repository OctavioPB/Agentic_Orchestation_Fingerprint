"""CLI for the pairwise (Bradley-Terry) audit of the Shadow Agent (ADR-021).

Spends one real judge call per planned comparison; ``--dry-run`` prints the count and makes
none. When an absolute judge run of the same model exists (``judge_audit``), the report
also says how well the two judging modes agree.

Usage::

    python -m services.evaluator.pairwise_audit --set v1 --anchors v1 --dry-run
    python -m services.evaluator.pairwise_audit --set v1 --anchors v1 --length-probe
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from services.evaluator.calibration import load_calibration_set, load_judge_run
from services.evaluator.pairwise import (
    analyze,
    collect_comparisons,
    load_anchor_set,
    new_run,
    plan_comparisons,
    plan_size,
    save_pairwise_run,
)
from services.evaluator.shadow_agent import _SHADOW_MODEL, SHADOW_RUBRIC_VERSION


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pairwise Bradley-Terry audit of the judge.")
    parser.add_argument("--set", default="v1", help="calibration set version")
    parser.add_argument("--anchors", default="v1", help="anchor set version")
    parser.add_argument("--model", default=_SHADOW_MODEL)
    parser.add_argument("--length-probe", action="store_true", help="also compare padded prompts")
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--dry-run", action="store_true", help="print the call count and stop")
    parser.add_argument("--no-save", action="store_true", help="do not write the pairwise run")
    args = parser.parse_args(argv)

    cal = load_calibration_set(args.set)
    anchors = load_anchor_set(args.anchors)
    if anchors.rubric_version != cal.rubric_version:
        print(
            f"anchor set is for rubric {anchors.rubric_version}, "
            f"calibration set for {cal.rubric_version}",
            file=sys.stderr,
        )
        return 2
    calls = plan_size(len(cal.items), anchors, length_probe=args.length_probe)
    print(f"{calls} judge calls ({len(cal.items)} items, model {args.model})", file=sys.stderr)
    if args.dry_run:
        return 0

    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        print("ANTHROPIC_API_KEY is not set", file=sys.stderr)
        return 2

    from services.evaluator.agents.genai_telemetry import configure_from_env
    from services.evaluator.agents.llm_client import AnthropicLLMClient

    configure_from_env("orchid-pairwise-audit")
    plan = plan_comparisons(cal.items, anchors, length_probe=args.length_probe)
    comparisons = asyncio.run(
        collect_comparisons(
            AnthropicLLMClient(api_key=api_key),
            plan,
            model=args.model,
            concurrency=args.concurrency,
        )
    )
    run = new_run(
        comparisons,
        set_version=cal.version,
        anchors=anchors,
        model_id=args.model,
        length_probe=args.length_probe,
    )
    absolute = load_judge_run(cal.version, args.model, SHADOW_RUBRIC_VERSION)
    report = analyze(run, cal.items, anchors, absolute=absolute.medians() if absolute else None)
    print(report.model_dump_json(indent=2))
    if not args.no_save:
        print(f"pairwise run saved to {save_pairwise_run(run)}", file=sys.stderr)
    return 1 if report.flags else 0


if __name__ == "__main__":
    raise SystemExit(main())
