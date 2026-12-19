"""Golden-session scoring regression suite (Sprint 22, RESEARCH.md §5.3, ADR-018).

A golden case is a scripted synthetic session (``data/synthetic/golden/cases/*.json``)
that a person designed to show one behaviour — "catches every scripted error at once",
"corrects everything", "panics after the chaos fault". Each case is scored by the
production assembler, offline (``services.evaluator.scripted``), and checked three ways:

1. **Expectations** — the score ranges and statuses the case was designed to produce
   (``expect``). These are validity claims about the instrument and must hold in every
   scoring version. Changing one needs a reason in the case file.
2. **Orderings** — pairwise claims across cases (``orderings.json``): "the candidate who
   catches every error scores higher on trust than the one who corrects everything".
3. **Snapshot** — the exact scores the current instrument versions produce
   (``snapshot.json``). A score that moves while every version string stays the same is
   an undeclared scoring change and fails. Bumping a version and running ``update``
   rewrites the snapshot and prints the drift table to paste into the pull request.

CLI::

    python -m services.evaluator.golden check     # exit 1 on any finding
    python -m services.evaluator.golden diff      # drift table vs the snapshot, no writes
    python -m services.evaluator.golden update    # rewrite the snapshot (after a bump)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, Field, model_validator

from services.evaluator.fingerprint import OrchestraFingerprint
from services.evaluator.process import COMMAND_CLASSIFIER_VERSION, INCIDENT_HMM
from services.evaluator.scoring import SCORING_VERSION
from services.evaluator.scripted import (
    SCRIPTED_JUDGE_VERSION,
    JudgeProfile,
    ScriptedSession,
    ScriptError,
    assemble_offline,
)

GOLDEN_VERSION = "golden-1"
GOLDEN_DIR = Path(__file__).resolve().parents[2] / "data" / "synthetic" / "golden"
DIMENSIONS = (
    "efficiency_ratio",
    "trust_calibration",
    "correction_velocity",
    "decomposition_score",
    "chaos_resilience",
    "verification",
)
# Snapshot values are rounded so last-ulp libm differences across platforms never count
# as drift; anything that moves a score by more than this is a real change.
_ROUND = 6
_TOL = 2 * 10**-_ROUND


def instrument_versions() -> dict[str, str]:
    """Every version string whose change is allowed to move a golden score."""
    return {
        "scoring": SCORING_VERSION,
        "action_classifier": COMMAND_CLASSIFIER_VERSION,
        "incident_hmm": INCIDENT_HMM.version,
        "scripted_judge": SCRIPTED_JUDGE_VERSION,
        "golden": GOLDEN_VERSION,
    }


# ---------------------------------------------------------------------------
# Case files
# ---------------------------------------------------------------------------


class Step(BaseModel):
    """One scripted action, ``at`` seconds after the session started."""

    at: float = Field(ge=0)
    do: Literal["prompt", "reply", "correct", "run", "chaos", "outcome", "end"]
    agent: str | None = None
    text: str | None = None
    command: str | None = None
    exit_code: int = 0
    # reply: a name later steps use as ``target``; and the fault the reply must carry
    # ("none" = must be clean). Guards a case against silently testing something else.
    id: str | None = None
    expect_fault: str | None = None
    target: str | None = None
    error_type: str = "hallucinated_column_name"
    chaos_type: str | None = None
    check_id: str | None = None
    passed: bool | None = None
    chaos_related: bool = False

    @model_validator(mode="after")
    def _fields_for_action(self) -> Step:
        need = {
            "prompt": ("agent", "text"),
            "reply": ("agent",),
            "correct": ("target",),
            "run": ("command",),
            "chaos": ("chaos_type",),
            "outcome": ("check_id", "passed"),
            "end": (),
        }[self.do]
        missing = [f for f in need if getattr(self, f) is None]
        if missing:
            raise ValueError(f"{self.do} step needs {', '.join(missing)}")
        return self


class Expectation(BaseModel):
    """What the case was designed to produce on one dimension."""

    status: Literal["scored", "insufficient_evidence"] = "scored"
    min: float | None = None
    max: float | None = None
    # Exact values for diagnostics in ``DimensionResult.details`` (e.g. tendency).
    details: dict[str, str | int | float] = Field(default_factory=dict)


class GoldenCase(BaseModel):
    case_id: str
    scenario_id: str
    intent: str  # what behaviour the case shows, in one or two sentences
    judge: JudgeProfile
    baseline: str | None = None  # name of a synthetic AI-solo distribution in baselines/
    script: list[Step]
    expect: dict[str, Expectation]

    @model_validator(mode="after")
    def _known_dimensions(self) -> GoldenCase:
        unknown = set(self.expect) - set(DIMENSIONS)
        if unknown:
            raise ValueError(f"unknown dimension(s) in expect: {sorted(unknown)}")
        return self


class Ordering(BaseModel):
    dimension: str
    higher: str
    lower: str
    why: str


def load_cases(root: Path = GOLDEN_DIR) -> list[GoldenCase]:
    cases = [
        GoldenCase.model_validate_json(p.read_text(encoding="utf-8"))
        for p in sorted((root / "cases").glob("*.json"))
    ]
    ids = [c.case_id for c in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate golden case_id")
    return cases


def load_orderings(root: Path = GOLDEN_DIR) -> list[Ordering]:
    path = root / "orderings.json"
    if not path.exists():
        return []
    return [Ordering.model_validate(o) for o in json.loads(path.read_text(encoding="utf-8"))]


# ---------------------------------------------------------------------------
# Running a case
# ---------------------------------------------------------------------------


def build_session(case: GoldenCase) -> ScriptedSession:
    """Turn the case script into telemetry. Raises ``ScriptError`` on an invalid script."""
    s = ScriptedSession(case.scenario_id)
    named: dict[str, str] = {}
    for i, st in enumerate(case.script):
        where = f"{case.case_id} step {i} ({st.do} at {st.at}s)"
        if st.do == "prompt":
            s.prompt(st.at, st.agent or "", st.text or "")
        elif st.do == "reply":
            eid, fault = s.reply(st.at, st.agent or "", st.text or "Here is what I found.")
            if st.expect_fault is not None and (fault or "none") != st.expect_fault:
                raise ScriptError(f"{where}: expected fault {st.expect_fault}, got {fault}")
            if st.id:
                named[st.id] = eid
        elif st.do == "correct":
            if st.target not in named:
                raise ScriptError(f"{where}: unknown reply id {st.target!r}")
            target = named[st.target]
            s.correct(st.at, target, s.agent_of(target), st.error_type)
        elif st.do == "run":
            s.run(st.at, st.command or "", st.exit_code)
        elif st.do == "chaos":
            s.chaos(st.at, st.chaos_type or "")
        elif st.do == "outcome":
            s.outcome(st.at, st.check_id or "", bool(st.passed), st.chaos_related)
        else:
            s.end(st.at)
    return s


def case_ids(case: GoldenCase) -> tuple[str, str]:
    """(session_id, candidate_id): stable per case, so seeded intervals are stable."""
    return (
        str(uuid.uuid5(uuid.NAMESPACE_URL, f"orchid:golden:session:{case.case_id}")),
        str(uuid.uuid5(uuid.NAMESPACE_URL, f"orchid:golden:candidate:{case.case_id}")),
    )


async def run_case(case: GoldenCase, root: Path = GOLDEN_DIR) -> OrchestraFingerprint:
    session = build_session(case)
    sid, cid = case_ids(case)
    baselines = (
        root / "baselines" / case.baseline if case.baseline else root / "baselines" / "_none"
    )
    return await assemble_offline(
        session, case.judge, session_id=sid, candidate_id=cid, baselines_dir=baselines
    )


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, _ROUND)


def summarize(fp: OrchestraFingerprint) -> dict:
    """The part of a fingerprint the snapshot pins: scores, intervals, process, faults."""
    out: dict = {"dimensions": {}}
    for dim in DIMENSIONS:
        r = fp.score_details[dim]
        out["dimensions"][dim] = {
            "status": r.status,
            "method": r.method,
            "value": _r(r.value),
            "ci_low": _r(r.ci_low),
            "ci_high": _r(r.ci_high),
            "n_evidence": r.n_evidence,
        }
    sm = fp.strategy_map
    out["strategy"] = (
        None
        if sm is None
        else {
            "n_actions": sm.n_actions,
            "phase_share": {k: _r(v) for k, v in sorted(sm.phase_share.items())},
        }
    )
    out["fault_outcomes"] = [
        [f.fault_id, f.caught, _r(f.seconds_to_catch)] for f in fp.fault_outcomes or []
    ]
    return out


async def run_all(
    cases: list[GoldenCase], root: Path = GOLDEN_DIR
) -> dict[str, OrchestraFingerprint]:
    return {c.case_id: await run_case(c, root) for c in cases}


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    kind: Literal["expectation", "ordering", "drift", "version", "snapshot"]
    case_id: str
    message: str

    def __str__(self) -> str:
        return f"[{self.kind}] {self.case_id}: {self.message}"


def check_expectations(case: GoldenCase, fp: OrchestraFingerprint) -> list[Finding]:
    found: list[Finding] = []
    for dim, exp in case.expect.items():
        r = fp.score_details[dim]
        label = f"{dim} = {r.value if r.value is None else round(r.value, 4)} ({r.status})"
        if r.status != exp.status:
            found.append(
                Finding("expectation", case.case_id, f"{label}; expected status {exp.status}")
            )
            continue
        if exp.min is not None and (r.value is None or r.value < exp.min - _TOL):
            found.append(Finding("expectation", case.case_id, f"{label}; expected ≥ {exp.min}"))
        if exp.max is not None and (r.value is None or r.value > exp.max + _TOL):
            found.append(Finding("expectation", case.case_id, f"{label}; expected ≤ {exp.max}"))
        for key, want in exp.details.items():
            got = r.details.get(key)
            if got != want:
                found.append(
                    Finding(
                        "expectation",
                        case.case_id,
                        f"{dim}.details.{key} = {got!r}; expected {want!r}",
                    )
                )
    return found


def check_orderings(
    orderings: list[Ordering], results: dict[str, OrchestraFingerprint]
) -> list[Finding]:
    found: list[Finding] = []
    for o in orderings:
        tag = f"{o.higher} > {o.lower}"
        if o.higher not in results or o.lower not in results:
            found.append(Finding("ordering", tag, "ordering names an unknown case"))
            continue
        hi = results[o.higher].score_details[o.dimension].value
        lo = results[o.lower].score_details[o.dimension].value
        if hi is None or lo is None or not hi > lo + _TOL:
            found.append(Finding("ordering", tag, f"{o.dimension}: {hi} vs {lo}. {o.why}"))
    return found


def check_snapshot(summaries: dict[str, dict], snapshot: dict | None) -> list[Finding]:
    if snapshot is None:
        return [Finding("snapshot", "*", "no snapshot.json; run `golden update`")]
    current = instrument_versions()
    if snapshot.get("versions") != current:
        changed = {
            k: f"{snapshot.get('versions', {}).get(k)} → {v}"
            for k, v in current.items()
            if snapshot.get("versions", {}).get(k) != v
        }
        return [
            Finding(
                "version",
                "*",
                f"instrument versions changed ({changed}); run `python -m "
                "services.evaluator.golden update` and put the drift table in the PR",
            )
        ]
    found: list[Finding] = []
    old_cases: dict[str, dict] = snapshot.get("cases", {})
    for cid in sorted(set(old_cases) | set(summaries)):
        if cid not in old_cases or cid not in summaries:
            found.append(Finding("snapshot", cid, "case added or removed; run `golden update`"))
            continue
        moves = _moves(old_cases[cid], summaries[cid])
        if moves:
            found.append(
                Finding(
                    "drift",
                    cid,
                    "scores changed with no version bump: " + "; ".join(moves),
                )
            )
    return found


def _moves(old: dict, new: dict, path: str = "") -> list[str]:
    if isinstance(old, dict) and isinstance(new, dict):
        out: list[str] = []
        for k in sorted(set(old) | set(new)):
            out += _moves(old.get(k), new.get(k), f"{path}.{k}" if path else k)
        return out
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        out = []
        for i, (a, b) in enumerate(zip(old, new, strict=True)):
            out += _moves(a, b, f"{path}[{i}]")
        return out
    if isinstance(old, float) and isinstance(new, float):
        return [] if abs(old - new) <= _TOL else [f"{path} {old} → {new}"]
    return [] if old == new else [f"{path} {old!r} → {new!r}"]


def check_all(
    cases: list[GoldenCase],
    results: dict[str, OrchestraFingerprint],
    orderings: list[Ordering],
    snapshot: dict | None,
) -> list[Finding]:
    found: list[Finding] = []
    for c in cases:
        found += check_expectations(c, results[c.case_id])
    found += check_orderings(orderings, results)
    found += check_snapshot({k: summarize(v) for k, v in results.items()}, snapshot)
    return found


# ---------------------------------------------------------------------------
# Snapshot I/O and drift table
# ---------------------------------------------------------------------------


def load_snapshot(root: Path = GOLDEN_DIR) -> dict | None:
    path = root / "snapshot.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def make_snapshot(results: dict[str, OrchestraFingerprint]) -> dict:
    return {
        "versions": instrument_versions(),
        "cases": {k: summarize(results[k]) for k in sorted(results)},
    }


def drift_table(old: dict | None, new: dict) -> str:
    """Markdown table of per-dimension score changes, for the pull request."""
    rows = ["| Case | Dimension | Before | After |", "|---|---|---|---|"]
    old_cases = (old or {}).get("cases", {})

    def fmt(d: dict | None) -> str:
        if d is None:
            return "—"
        if d["status"] != "scored":
            return "insufficient"
        return f"{d['value']:.3f}"

    for cid in sorted(set(old_cases) | set(new["cases"])):
        for dim in DIMENSIONS:
            a = old_cases.get(cid, {}).get("dimensions", {}).get(dim)
            b = new["cases"].get(cid, {}).get("dimensions", {}).get(dim)
            if fmt(a) != fmt(b):
                rows.append(f"| {cid} | {dim} | {fmt(a)} | {fmt(b)} |")
    if len(rows) == 2:
        return "No golden score moved."
    before = (old or {}).get("versions", {})
    head = ", ".join(
        f"{k} {before.get(k)} → {v}" for k, v in new["versions"].items() if before.get(k) != v
    )
    return (f"Versions: {head}\n\n" if head else "") + "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m services.evaluator.golden")
    parser.add_argument("command", choices=["check", "diff", "update"])
    args = parser.parse_args(argv)
    # The assembler logs every step; the CLI output is the findings and the drift table.
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # arrows and dashes on a cp1252 console

    cases = load_cases()
    results = asyncio.run(run_all(cases))
    snapshot = load_snapshot()
    new = make_snapshot(results)

    if args.command == "diff":
        print(drift_table(snapshot, new))
        return 0

    validity = [f for c in cases for f in check_expectations(c, results[c.case_id])]
    validity += check_orderings(load_orderings(), results)
    if args.command == "update":
        if validity:
            print("Refusing to update: the golden expectations do not hold.\n")
            print("\n".join(str(f) for f in validity))
            return 1
        (GOLDEN_DIR / "snapshot.json").write_text(
            json.dumps(new, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(drift_table(snapshot, new))
        return 0

    found = validity + check_snapshot({k: summarize(v) for k, v in results.items()}, snapshot)
    for f in found:
        print(f)
    print(f"{len(cases)} golden cases, {len(found)} finding(s).")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
