"""AI-solo baseline distributions (Sprint 14, RESEARCH.md §5.1, ADR-009).

The AI-solo run of a scenario is stochastic, so its baseline is a *distribution* of runs,
not one number. Each run is recorded like a candidate session — the same sandbox, the same
outcome checks — and reduced to (outcome checks passed, duration). The efficiency
dimension then asks how often the human+AI team beat the AI alone (Rule 4: always against
the AI-solo runs of the same scenario version).

File: ``data/scenarios/agents/baseline/<scenario_id>_ai_solo_runs.json``.

CLI — append one AI-solo session (events JSON as archived by the teardown DAG)::

    python -m services.evaluator.baseline add --scenario scenario_corrupted_warehouse_v2 \\
        --session runs/ai_solo_017.json --model gpt-4o-2024-08-06
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from services.evaluator.outcome import extract_outcome, load_outcome_checks

BASELINES_DIR = Path(__file__).resolve().parents[2] / "data" / "scenarios" / "agents" / "baseline"

# Below this many runs the distribution is too thin to compare against (RESEARCH.md §5.1).
MIN_BASELINE_RUNS = 20


class AiSoloRun(BaseModel):
    run_id: str
    model_id: str
    duration_sec: float = Field(gt=0)
    # check_id → passed, from the run's OUTCOME_CHECKED events.
    checks: dict[str, bool]
    recorded_at: str | None = None
    # Harness metadata (services/orchestrator/ai_solo.py); None for manually added runs.
    prompt_version: str | None = None
    end_reason: str | None = None
    steps: int | None = None
    llm_calls: int | None = None
    total_tokens: int | None = None
    # Synthetic background traffic fed to the sandbox pipeline during the run (ADR-009 §8):
    # one PROMPT_SENT every traffic_interval_sec; None = no feeder (pre-feeder runs).
    traffic_interval_sec: float | None = None
    traffic_events: int | None = None


class AiSoloDistribution(BaseModel):
    scenario_id: str
    checks_version: str
    runs: list[AiSoloRun] = Field(default_factory=list)

    def outcome_fraction(self, run: AiSoloRun, check_ids: list[str]) -> float | None:
        if not check_ids or any(cid not in run.checks for cid in check_ids):
            return None
        return sum(run.checks[cid] for cid in check_ids) / len(check_ids)


def distribution_path(scenario_id: str, baselines_dir: Path = BASELINES_DIR) -> Path:
    return baselines_dir / f"{scenario_id}_ai_solo_runs.json"


def load_distribution(
    scenario_id: str, baselines_dir: Path = BASELINES_DIR
) -> AiSoloDistribution | None:
    path = distribution_path(scenario_id, baselines_dir)
    if not path.exists():
        return None
    return AiSoloDistribution.model_validate_json(path.read_text(encoding="utf-8"))


def run_from_events(events: list[dict], *, run_id: str, model_id: str) -> AiSoloRun:
    """Reduce an AI-solo session's events to one baseline run. Raises on unusable input."""
    started = ended = None
    for e in events:
        if e.get("event_type") == "SCENARIO_STARTED" and started is None:
            started = _ts(e)
        elif e.get("event_type") == "SCENARIO_ENDED":
            ended = _ts(e)
    if started is None or ended is None:
        raise ValueError("AI-solo session lacks SCENARIO_STARTED or SCENARIO_ENDED")
    duration = (ended - started).total_seconds()
    if duration <= 0:
        raise ValueError("AI-solo session has a non-positive duration")
    outcome = extract_outcome(events)
    if outcome is None:
        raise ValueError("AI-solo session has no OUTCOME_CHECKED events")
    return AiSoloRun(
        run_id=run_id,
        model_id=model_id,
        duration_sec=duration,
        checks=outcome.results,
        recorded_at=datetime.now(UTC).isoformat(),
    )


def add_run(
    scenario_id: str,
    events: list[dict],
    *,
    run_id: str,
    model_id: str,
    baselines_dir: Path = BASELINES_DIR,
    scenarios_root: Path | None = None,
    run_meta: dict[str, Any] | None = None,
) -> AiSoloDistribution:
    """Append one run to the scenario's distribution, creating the file if needed.

    Refuses a run recorded under a different outcome-check version than the distribution's
    (or the scenario's current one): mixing versions would compare unlike outcomes.
    """
    checks = (
        load_outcome_checks(scenario_id, scenarios_root)
        if scenarios_root is not None
        else load_outcome_checks(scenario_id)
    )
    if checks is None:
        raise ValueError(f"{scenario_id} declares no outcome checks; cannot record a baseline")
    run = run_from_events(events, run_id=run_id, model_id=model_id)
    if run_meta:
        run = run.model_copy(update=run_meta)
    outcome = extract_outcome(events)
    if outcome is not None and outcome.checks_version not in (None, checks.version):
        raise ValueError(
            f"run used checks {outcome.checks_version}, scenario is on {checks.version}"
        )
    missing = [cid for cid in checks.check_ids if cid not in run.checks]
    if missing:
        raise ValueError(f"run is missing outcome checks: {', '.join(missing)}")

    path = distribution_path(scenario_id, baselines_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Several AI-solo DAG runs may finish at once: read-modify-write under a lock.
    with _file_lock(path):
        dist = load_distribution(scenario_id, baselines_dir) or AiSoloDistribution(
            scenario_id=scenario_id, checks_version=checks.version
        )
        if dist.checks_version != checks.version:
            raise ValueError(
                f"distribution is on checks {dist.checks_version}, scenario is on {checks.version}"
            )
        if any(r.run_id == run_id for r in dist.runs):
            raise ValueError(f"run_id {run_id} already recorded")
        dist.runs.append(run)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(dist.model_dump_json(indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    return dist


# Errors meaning "another holder has the lock". On Windows, opening a lock file another
# holder is still deleting raises PermissionError (delete pending), not FileExistsError.
_LOCK_BUSY_ERRORS: tuple[type[OSError], ...] = (
    (FileExistsError, PermissionError) if sys.platform == "win32" else (FileExistsError,)
)


@contextlib.contextmanager
def _file_lock(path: Path, timeout_sec: float = 60.0) -> Iterator[None]:
    """Cross-process exclusive lock via an O_EXCL lock file next to *path*."""
    lock = path.with_suffix(path.suffix + ".lock")
    deadline = time.monotonic() + timeout_sec
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except _LOCK_BUSY_ERRORS:
            if time.monotonic() > deadline:
                raise TimeoutError(f"could not lock {path} (stale {lock.name}?)") from None
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(fd)
        lock.unlink(missing_ok=True)


def _ts(event: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(event.get("timestamp", "")).replace("Z", "+00:00"))
    except ValueError:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record AI-solo baseline runs.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add", help="append one AI-solo session to the distribution")
    add.add_argument("--scenario", required=True)
    add.add_argument("--session", required=True, type=Path, help="session JSON with 'events'")
    add.add_argument("--model", required=True, help="sub-agent model id used by the run")
    add.add_argument("--run-id", default=None, help="defaults to the session_id")
    show = sub.add_parser("show", help="summarise a scenario's distribution")
    show.add_argument("--scenario", required=True)
    args = parser.parse_args(argv)

    if args.cmd == "add":
        data = json.loads(args.session.read_text(encoding="utf-8"))
        run_id = args.run_id or data.get("session_id") or args.session.stem
        try:
            dist = add_run(args.scenario, data["events"], run_id=run_id, model_id=args.model)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"{args.scenario}: {len(dist.runs)} run(s); {MIN_BASELINE_RUNS} needed to score")
        return 0

    dist = load_distribution(args.scenario)
    if dist is None:
        print(f"{args.scenario}: no AI-solo distribution recorded")
        return 1
    durations = sorted(r.duration_sec for r in dist.runs)
    print(
        f"{args.scenario} (checks {dist.checks_version}): {len(dist.runs)} run(s), "
        f"median {durations[len(durations) // 2]:.0f}s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
