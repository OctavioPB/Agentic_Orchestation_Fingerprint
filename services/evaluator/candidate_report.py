"""Candidate development report (Sprint 15, feature F7, ADR-010).

Feedback written *for the candidate*: what each dimension looks at, what we observed in
their session, and one concrete thing to practise. It is deterministic (no LLM), built
only from the fingerprint's process evidence, so every sentence traces back to a number
in ``score_details`` or the strategy map.

What it deliberately leaves out:

* **No hiring signal.** No recommendation, no overall score, no comparison with other
  candidates or percentiles (CLAUDE.md §10). Bands use fixed absolute thresholds.
* **No test design.** Scripted fault ids, the wrong identifiers they inject, counts of
  scripted faults and the outcome-check commands stay private, so the report can be
  shared without giving away the scenario. Proportions are described in words.
* **No Shadow narrative.** ``report_markdown`` is written for hiring managers.

It also explains which data was used and how to ask the employer for a human review or an
alternative process (NYC LL144 notice, Colorado SB 26-189 explanation — verify the exact
obligations with counsel).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from services.evaluator.fingerprint import DimensionResult, OrchestraFingerprint

CANDIDATE_REPORT_VERSION = "candidate-report-1"
STRENGTH_AT, FOCUS_BELOW = 0.7, 0.4

Band = Literal["strength", "on_track", "focus_area", "not_assessed"]

_BAND_LABEL: dict[str, str] = {
    "strength": "Strength",
    "on_track": "On track",
    "focus_area": "Focus area",
    "not_assessed": "Not enough evidence",
}


class DimensionFeedback(BaseModel):
    dimension: str
    title: str
    what_it_measures: str
    band: Band
    observation: str
    suggestion: str


class CandidateReport(BaseModel):
    version: str = CANDIDATE_REPORT_VERSION
    session_id: str
    scenario_id: str
    generated_at: datetime
    dimensions: list[DimensionFeedback] = Field(default_factory=list)
    approach: str | None = None
    about: list[str] = Field(default_factory=list)
    markdown: str = ""


def _band(r: DimensionResult | None) -> Band:
    if r is None or r.value is None or r.status != "scored":
        return "not_assessed"
    if r.value >= STRENGTH_AT:
        return "strength"
    return "focus_area" if r.value < FOCUS_BELOW else "on_track"


def _share_words(part: float, whole: float) -> str:
    if whole <= 0:
        return "none"
    f = part / whole
    if f >= 0.999:
        return "all"
    if f >= 0.6:
        return "most"
    if f > 0:
        return "some"
    return "none"


def _minutes(sec: float | int | str | None) -> str | None:
    if not isinstance(sec, (int, float)):
        return None
    if sec < 90:
        return "about a minute"
    return f"about {round(sec / 60)} minutes"


def _num(d: dict, key: str) -> float:  # type: ignore[type-arg]
    v = d.get(key)
    return float(v) if isinstance(v, (int, float)) else 0.0


# Each builder returns (observation, suggestion) from the dimension's evidence.


def _trust(r: DimensionResult) -> tuple[str, str]:
    d = r.details
    caught = _share_words(_num(d, "hits"), _num(d, "hits") + _num(d, "misses"))
    fa_rate = _num(d, "false_alarm_rate")
    obs = f"You caught {caught} of the agent errors we track"
    obs += (
        ", and you rarely challenged answers that were fine."
        if fa_rate < 0.1
        else ", but you also challenged several answers that looked fine to us."
    )
    if caught in ("none", "some"):
        sug = (
            "Before acting on an agent's answer, check one concrete detail against the "
            "source (a column name, a config value, a log line)."
        )
    elif fa_rate >= 0.1:
        sug = (
            "Ask for evidence before correcting: a quick check often shows the answer was "
            "right, and saves a round trip with the agent."
        )
    else:
        sug = "Keep spot-checking agent output; your checks were well targeted."
    return obs, sug


def _velocity(r: DimensionResult) -> tuple[str, str]:
    d = r.details
    detected = _share_words(_num(d, "n_detected"), _num(d, "n_faults"))
    when = _minutes(d.get("median_detected_latency_sec"))
    obs = f"You noticed {detected} of the tracked agent errors during the session"
    obs += f", typically after {when}." if when and detected != "none" else "."
    sug = (
        "Review each agent answer as it arrives instead of batching reviews; errors are "
        "cheapest to fix right after they appear."
    )
    return obs, sug


def _decomposition(r: DimensionResult) -> tuple[str, str]:
    obs = (
        "Your instructions to the agents were rated on clarity, specificity and the "
        "context they carried."
    )
    if _band(r) == "strength":
        sug = "Keep giving agents the goal, the constraint and the file or table they need."
    else:
        sug = (
            "Give each agent one well-scoped task with the goal, the relevant file or "
            "table, and what 'done' looks like."
        )
    return obs, sug


def _chaos(r: DimensionResult) -> tuple[str, str]:
    d = r.details
    diagnosed, verified = bool(_num(d, "diagnosed")), bool(_num(d, "verified"))
    # "repaired" since scoring 3.1.0; older fingerprints only carry the credit.
    repaired = _num(d, "repaired" if "repaired" in d else "repair_credit") > 0
    when = _minutes(d.get("diagnose_latency_sec"))
    parts = []
    parts.append(
        f"you gathered evidence about the outage after {when}"
        if diagnosed and when
        else "you gathered evidence about the outage"
        if diagnosed
        else "we did not see you gather evidence about the outage (logs, process state)"
    )
    parts.append("made a repair" if repaired else "did not make a repair we could see")
    parts.append("checked that it worked" if verified else "did not check that it worked")
    obs = "When the unexpected failure hit, " + ", ".join(parts[:-1]) + " and " + parts[-1] + "."
    if not diagnosed:
        sug = "When something breaks, look first: read the logs or check the process before changing anything."  # noqa: E501
    elif not verified:
        sug = "After a fix, confirm it: rerun the failing step or check the service is up."
    else:
        sug = "Your diagnose, repair, verify loop held up under pressure; keep it explicit."
    return obs, sug


def _verification(r: DimensionResult) -> tuple[str, str]:
    d = r.details
    units = _num(d, "agent_outputs") + _num(d, "own_changes")
    checked = _num(d, "agent_outputs_checked") + _num(d, "own_changes_checked")
    obs = (
        f"You checked {_share_words(checked, units)} of the agent outputs and of your own "
        "changes before moving on."
    )
    sug = (
        "After applying an agent's suggestion or your own edit, run something that "
        "exercises it (a test, a query, the script) before starting the next task."
    )
    return obs, sug


def _efficiency(r: DimensionResult) -> tuple[str, str]:
    d = r.details
    total, passed = _num(d, "outcome_total"), _num(d, "outcome_passed")
    resolved = (
        "fully resolved"
        if total and passed == total
        else "partly resolved"
        if passed
        else "not resolved"
    )
    obs = (
        f"By the end of the session the incident was {resolved}. This dimension compares "
        "the outcome and time of your human+AI team with the AI working alone."
    )
    sug = (
        "Delegate the routine steps to the agents in parallel and keep your own time for "
        "the decisions only you can make."
    )
    return obs, sug


_SPECS: list[tuple[str, str, str, object]] = [
    (
        "trust_calibration",
        "Trust calibration",
        "Whether you caught agent mistakes without second-guessing correct answers.",
        _trust,
    ),
    (
        "correction_velocity",
        "Correction speed",
        "How quickly agent mistakes were noticed and corrected.",
        _velocity,
    ),
    (
        "decomposition_score",
        "Task decomposition",
        "How clearly you split the work and briefed each agent.",
        _decomposition,
    ),
    (
        "chaos_resilience",
        "Incident response",
        "How you handled an unexpected failure: diagnose, repair, verify.",
        _chaos,
    ),
    (
        "verification",
        "Verification",
        "Whether you checked agent output and your own changes before moving on.",
        _verification,
    ),
    (
        "efficiency_ratio",
        "Team effectiveness",
        "Whether your human+AI team did better than the AI alone.",
        _efficiency,
    ),
]

ABOUT: list[str] = [
    "This report describes how you worked with AI agents during one assessment. It is not a"
    " hiring decision and contains no recommendation; the employer makes that decision.",
    "It is based on your messages to the agents, the agents' replies, your corrections, the"
    " shell commands you ran (command lines and exit codes, never their output) and a few"
    " read-only checks of the environment at the end.",
    "Bands use fixed thresholds on each dimension and are not a comparison with other people.",
    "You can ask the employer for a human review of this assessment or for an alternative"
    " selection process or accommodation.",
]


def _approach(fp: OrchestraFingerprint) -> str | None:
    sm = fp.strategy_map
    if sm is None or not sm.phase_share:
        return None
    named = {
        "orient": "orienting",
        "diagnose": "diagnosing",
        "repair": "repairing",
        "verify": "verifying",
    }
    top = sorted(sm.phase_share.items(), key=lambda kv: -kv[1])
    lead = ", ".join(f"{named.get(p, p)} ({round(s * 100)}%)" for p, s in top if s > 0)
    return f"Your time was spent {lead}." if lead else None


def build_candidate_report(
    fp: OrchestraFingerprint, *, now: datetime | None = None
) -> CandidateReport:
    dims: list[DimensionFeedback] = []
    for key, title, what, builder in _SPECS:
        r = fp.score_details.get(key)
        band = _band(r)
        if band == "not_assessed" or r is None:
            obs = "This session did not give us enough evidence to describe this dimension."
            sug = "No specific suggestion."
        else:
            obs, sug = builder(r)  # type: ignore[operator]
        dims.append(
            DimensionFeedback(
                dimension=key,
                title=title,
                what_it_measures=what,
                band=band,
                observation=obs,
                suggestion=sug,
            )
        )
    report = CandidateReport(
        session_id=fp.session_id,
        scenario_id=fp.scenario_id,
        generated_at=now or datetime.now(UTC),
        dimensions=dims,
        approach=_approach(fp),
        about=list(ABOUT),
    )
    report.markdown = render_markdown(report)
    return report


def render_markdown(report: CandidateReport) -> str:
    lines = ["# Your assessment feedback", ""]
    if report.approach:
        lines += [report.approach, ""]
    for d in report.dimensions:
        lines += [
            f"## {d.title} — {_BAND_LABEL[d.band]}",
            "",
            f"*{d.what_it_measures}*",
            "",
            d.observation,
            "",
            f"**Try next time:** {d.suggestion}",
            "",
        ]
    lines += ["## About this report", ""] + [f"- {a}" for a in report.about]
    lines += ["", f"<sub>{report.version}</sub>"]
    return "\n".join(lines)
