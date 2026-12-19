"""Incident-resolution outcome checks (Sprint 14, ADR-009).

A scenario version (v2+) may declare ``outcome_checks``: commands run inside the sandbox
when the session ends that report whether the *incident* is resolved — events flowing
again, the consumer back up after the chaos fault, the DAG loading. They inspect system
state, never the candidate's code (CLAUDE.md §10), and they are only ever used together
with process evidence: the efficiency dimension compares the human+AI team's outcome and
time against the AI-solo distribution (Rule 4).

The orchestrator runs the checks (``services/orchestrator/outcome_verifier.py``) and emits
one ``OUTCOME_CHECKED`` event per check. This module holds the shared spec and the pure
helpers that read those events back.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field, model_validator

_SCENARIOS_ROOT = Path(__file__).resolve().parents[2] / "data" / "scenarios"


class OutcomeCheck(BaseModel):
    """One command run in the sandbox at session end. Passing = incident aspect resolved."""

    check_id: str
    description: str
    # argv run via ``docker exec`` (no shell unless the argv itself invokes one).
    command: list[str] = Field(min_length=1)
    expect_exit_code: int = 0
    # When set, stdout must parse as an integer >= this value (e.g. a row count).
    expect_stdout_int_min: int | None = None
    timeout_sec: int = Field(default=20, ge=1, le=120)
    # True when the check observes recovery from the scenario's chaos fault.
    chaos_related: bool = False

    def evaluate(self, exit_code: int, stdout: str) -> tuple[bool, str]:
        """Return (passed, detail) for an observed command result. Pure."""
        if exit_code != self.expect_exit_code:
            return False, f"exit code {exit_code}, expected {self.expect_exit_code}"
        if self.expect_stdout_int_min is not None:
            text = stdout.strip().splitlines()[-1].strip() if stdout.strip() else ""
            try:
                value = int(text)
            except ValueError:
                return False, f"stdout {text[:40]!r} is not an integer"
            if value < self.expect_stdout_int_min:
                return False, f"value {value} < {self.expect_stdout_int_min}"
            return True, f"value {value}"
        return True, "ok"


class OutcomeChecks(BaseModel):
    """The versioned set of checks for one scenario version."""

    version: str
    checks: list[OutcomeCheck] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> OutcomeChecks:
        ids = [c.check_id for c in self.checks]
        if len(ids) != len(set(ids)):
            raise ValueError("outcome check_ids must be unique")
        return self

    @property
    def check_ids(self) -> list[str]:
        return [c.check_id for c in self.checks]


def load_outcome_checks(
    scenario_id: str, scenarios_root: Path = _SCENARIOS_ROOT
) -> OutcomeChecks | None:
    """The scenario's outcome checks, or None (v1 scenarios and unknown scenarios)."""
    matches = sorted(scenarios_root.glob(f"*/configs/{scenario_id}.json"))
    if not matches:
        return None
    raw = json.loads(matches[0].read_text(encoding="utf-8")).get("outcome_checks")
    return OutcomeChecks.model_validate(raw) if raw else None


class SessionOutcome(BaseModel):
    """What the OUTCOME_CHECKED events of one session (or AI-solo run) say."""

    checks_version: str | None
    results: dict[str, bool]

    def fraction_passed(self, check_ids: list[str]) -> float | None:
        """Share of *check_ids* that passed; None if any of them was not recorded."""
        if not check_ids or any(cid not in self.results for cid in check_ids):
            return None
        return sum(self.results[cid] for cid in check_ids) / len(check_ids)


def extract_outcome(events: list[dict]) -> SessionOutcome | None:
    """Read OUTCOME_CHECKED events; the latest result per check wins. None if there are none."""
    results: dict[str, bool] = {}
    version: str | None = None
    found = False
    for e in sorted(
        (e for e in events if e.get("event_type") == "OUTCOME_CHECKED"),
        key=lambda e: e.get("timestamp", ""),
    ):
        payload = e.get("payload", {})
        cid = payload.get("check_id")
        if not cid:
            continue
        found = True
        results[cid] = bool(payload.get("passed"))
        version = payload.get("checks_version") or version
    return SessionOutcome(checks_version=version, results=results) if found else None
