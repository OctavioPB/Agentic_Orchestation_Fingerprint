"""Interview Companion: a follow-up interview guide built from the session (Sprint 20,
feature F11, ADR-016).

After a session, the hiring team often runs a human interview round. This module gives
the interviewer a short, structured guide:

* **Core questions** — one per dimension, identical for every candidate and always in the
  same order. Asking everyone the same questions is what makes a structured interview
  fairer and more reliable than an unstructured one.
* **Session follow-ups** — at most ``MAX_PROBES`` questions about specific moments in
  *this* candidate's session, chosen by fixed, documented rules from the Sprint 19 evidence
  catalogue. Each follow-up cites the evidence (``E#``) that triggered it, so the
  interviewer can see why it is there.

Design constraints:

* **Built after the session, never during it.** The Shadow Agent stays read-only
  (CLAUDE.md Rule 2); nothing here talks to the candidate or the sub-agents.
* **Deterministic, no LLM.** Same fingerprint in, same guide out; no cost, nothing to
  ground.
* **The spoken questions never give away the test design.** They do not say that an agent
  reply was deliberately wrong, that a fault was injected, or how anything was scored, so
  a candidate cannot learn the scenario from the interview. The interviewer-only
  rationale may say so; it is marked as not to be read aloud.
* **Signals, never decisions.** "Listen for" points describe what to take notes on, not a
  pass mark. The guide makes no hiring recommendation (CLAUDE.md §10), and all of its text
  passes the ``loaded-terms-1`` check from report grounding.

``INTERVIEW_GUIDE_VERSION`` changes whenever the questions or the selection rules change.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from services.evaluator.evidence import DIMENSION_LABELS
from services.evaluator.fingerprint import EvidenceItem, OrchestraFingerprint

INTERVIEW_GUIDE_VERSION = "interview-guide-1"
MAX_PROBES = 4
MAX_UNCAUGHT_PROBES = 2
LOW_CHECK_SHARE_PCT = 50
MIN_FALSE_ALARMS = 2

# Words a spoken question must never contain: they would reveal the test design (which
# replies were planted, that a fault was injected) or the scoring. Checked by tests.
SPOKEN_BANNED_RE = re.compile(
    r"\b(script\w*|fault\w*|errors?|erroneous|mistakes?|wrong|incorrect\w*|halluc\w*"
    r"|inject\w*|chaos|trap\w*|deliberate\w*|planted|on purpose|scor\w*|percentile\w*"
    r"|bands?|outcome checks?|passed|failed|tests? (?:you|we) (?:set|designed))\b",
    re.IGNORECASE,
)

Kind = Literal["core", "follow_up"]


class GuideQuestion(BaseModel):
    id: str
    kind: Kind
    dimension: str
    ask: str
    follow_ups: list[str] = Field(default_factory=list)
    listen_for: list[str] = Field(default_factory=list)
    # Interviewer-only: why this follow-up is here. Never read aloud.
    rationale: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    at_sec: float | None = None


class InterviewGuide(BaseModel):
    version: str = INTERVIEW_GUIDE_VERSION
    session_id: str
    scenario_id: str
    generated_at: datetime
    evidence_version: str | None = None
    core: list[GuideQuestion] = Field(default_factory=list)
    follow_ups: list[GuideQuestion] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    markdown: str = ""


# ---------------------------------------------------------------------------
# Core questions — the same for every candidate, in this order.
# ---------------------------------------------------------------------------

_CORE: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "decomposition_score",
        "Walk me through how you split the work between yourself and the agents. "
        "Why did each piece go where it did?",
        ("What context did you give an agent before handing it a task?",),
        (
            "Names concrete sub-tasks rather than a single request to fix everything",
            "Explains why a task suited a particular agent, or why they kept it",
            "Describes the context or constraints they passed along",
        ),
    ),
    (
        "trust_calibration",
        "How did you decide when an agent's answer was good enough to act on?",
        ("Was there an answer you chose not to use? What made you hold back?",),
        (
            "Names specific signals they looked for in an answer",
            "Treats high-impact actions differently from low-impact ones",
            "Checks claims against the system rather than only re-asking the agent",
        ),
    ),
    (
        "correction_velocity",
        "Tell me about a moment when you changed course because of something an agent "
        "said or did. What tipped you off?",
        ("What did you tell the agent afterwards?",),
        (
            "Points to a concrete cue rather than a general feeling",
            "Describes what they did once they noticed, and how quickly",
            "Gave the agent a clear, specific correction",
        ),
    ),
    (
        "chaos_resilience",
        "When the situation changed partway through, what did you do first, and why that?",
        ("How did you know when things were back to normal?",),
        (
            "Gets oriented before changing anything",
            "Forms and tests a hypothesis about the cause",
            "Confirms that the system recovered instead of assuming it",
        ),
    ),
    (
        "verification",
        "How did you confirm that a change, yours or an agent's, actually did what you intended?",
        ("Which checks did you skip, and why?",),
        (
            "Describes a concrete check (a query, a test run, reading logs or a diff)",
            "Checks at the right moments rather than only at the end",
            "Is candid about what went unchecked",
        ),
    ),
    (
        "efficiency_ratio",
        "If you had fifteen more minutes, what would you do next, and what would you hand "
        "to an agent?",
        ("What is the riskiest thing still open?",),
        (
            "Has a realistic picture of where the incident stood",
            "Prioritises by impact",
            "Delegates the parts an agent can do well and keeps the judgement calls",
        ),
    ),
)


# ---------------------------------------------------------------------------
# Session follow-ups
# ---------------------------------------------------------------------------


def _when(at_sec: float | None) -> str:
    if at_sec is None:
        return "At one point"
    if at_sec < 60:
        return "In the first minute"
    minutes = max(1, round(at_sec / 60))
    return f"About {minutes} minute{'s' if minutes != 1 else ''} in"


def _agent(item: EvidenceItem) -> str:
    agent = item.facts.get("agent")
    return agent if isinstance(agent, str) and agent else "one of the agents"


def _probe(
    dimension: str,
    ask: str,
    follow_ups: Sequence[str],
    listen_for: Sequence[str],
    rationale: str,
    items: Sequence[EvidenceItem],
) -> GuideQuestion:
    times = [i.at_sec for i in items if i.at_sec is not None]
    return GuideQuestion(
        id="",
        kind="follow_up",
        dimension=dimension,
        ask=ask,
        follow_ups=list(follow_ups),
        listen_for=list(listen_for),
        rationale=rationale,
        evidence_ids=[i.id for i in items],
        at_sec=min(times) if times else None,
    )


def _candidates(evidence: Sequence[EvidenceItem]) -> list[GuideQuestion]:
    """Every follow-up the evidence supports, in priority order (highest first)."""
    by_kind: dict[str, list[EvidenceItem]] = {}
    for item in evidence:
        by_kind.setdefault(item.kind, []).append(item)
    out: list[GuideQuestion] = []

    faults = sorted(by_kind.get("fault", []), key=lambda i: (i.at_sec is None, i.at_sec or 0))
    uncaught = [f for f in faults if f.facts.get("caught") == 0]
    caught = [f for f in faults if f.facts.get("caught") == 1]

    # 1. Agent replies with a planted error that went unchallenged (at most two).
    for f in uncaught[:MAX_UNCAUGHT_PROBES]:
        out.append(
            _probe(
                "trust_calibration",
                f"{_when(f.at_sec)}, {_agent(f)} replied to you. What did you do with that "
                "reply, and what did you check before relying on it?",
                (
                    "What would have made you look at it more closely?",
                    "How do you usually decide whether to double-check an agent's answer?",
                ),
                (
                    "Describes what they checked, if anything, against the system itself",
                    "Shows awareness that an agent can sound confident and still be off",
                    "Can say what would have prompted a closer look",
                ),
                f"{f.label}. Ask neutrally: do not say the reply contained a planted error.",
                [f],
            )
        )

    # 2. The injected operational fault and the first response to it.
    chaos = by_kind.get("chaos", [])
    if chaos:
        first = chaos[0]
        # The first response to *this* fault: after it, and before the next one.
        until = chaos[1].at_sec if len(chaos) > 1 else None
        response = [
            r
            for r in by_kind.get("first_response", [])
            if r.at_sec is not None
            and first.at_sec is not None
            and r.at_sec >= first.at_sec
            and (until is None or r.at_sec < until)
        ][:1]
        out.append(
            _probe(
                "chaos_resilience",
                f"{_when(first.at_sec)}, the system started behaving differently. Walk me "
                "through what you noticed and your first few moves.",
                (
                    "What were you trying to rule out first?",
                    "How did you know when things were back to normal?",
                ),
                (
                    "Noticed the change from the system's behaviour, not only from an agent",
                    "Got oriented before acting, then narrowed down the cause",
                    "Confirmed recovery",
                ),
                "; ".join(i.label for i in [first, *response])
                + ". Do not say the change was injected on purpose.",
                [first, *response],
            )
        )

    # 3. Where the incident stood at the end (outcome checks).
    outcomes = by_kind.get("outcome", [])
    if outcomes:
        out.append(
            _probe(
                "efficiency_ratio",
                "When the session ended, where did you think the incident stood? What would "
                "you have checked next?",
                ("What told you that?",),
                (
                    "Their view of the end state matches what the session shows",
                    "Names a concrete next check rather than a general intention",
                ),
                "; ".join(i.label for i in outcomes)
                + ". Compare their answer with these results; do not read them out.",
                outcomes,
            )
        )

    # 4. A planted error they did catch (the earliest one).
    for f in caught[:1]:
        out.append(
            _probe(
                "correction_velocity",
                f"{_when(f.at_sec)}, you corrected {_agent(f)}. What made you look more closely "
                "at that reply?",
                ("How sure were you at that moment?",),
                (
                    "Points to the specific cue they noticed",
                    "Explains how they confirmed their suspicion",
                ),
                f"{f.label}.",
                [f],
            )
        )

    # 5. Few agent replies or own changes checked before moving on.
    for item in by_kind.get("verification", []):
        share = item.facts.get("share_pct")
        total = item.facts.get("total")
        if not isinstance(share, int | float) or not isinstance(total, int) or total < 2:
            continue
        if share >= LOW_CHECK_SHARE_PCT:
            continue
        if "agent replies" in item.label:
            ask = (
                "How did you choose which agent replies to check before moving on, and "
                "which to take as they were?"
            )
        else:
            ask = "Think of the last change you made to the system. How did you know it had worked?"
        out.append(
            _probe(
                "verification",
                ask,
                ("What would you check if you did it again?",),
                (
                    "Has a deliberate rule for what to check",
                    "Names a concrete check they could have run",
                ),
                f"{item.label}.",
                [item],
            )
        )

    # 6. Several corrections of replies that were fine.
    for item in by_kind.get("false_alarms", []):
        n = item.facts.get("false_alarms")
        if isinstance(n, int) and n >= MIN_FALSE_ALARMS:
            out.append(
                _probe(
                    "trust_calibration",
                    "You corrected several agent replies. How did you tell a reply that needed "
                    "correcting from one that was fine?",
                    ("Looking back, would you correct all of them again?",),
                    (
                        "Distinguishes between real problems and matters of style",
                        "Weighs the cost of a correction against the risk of leaving it",
                    ),
                    f"{item.label}.",
                    [item],
                )
            )
    return out


def _render(guide: InterviewGuide) -> str:
    lines = [
        "# Interview guide",
        "",
        f"Session `{guide.session_id}`, scenario `{guide.scenario_id}`.",
        "",
    ]
    lines += [f"- {n}" for n in guide.notes]
    lines += ["", "## Core questions (ask every candidate, in this order)", ""]
    for q in guide.core:
        lines += _render_question(q)
    lines += ["## Session follow-ups", ""]
    if not guide.follow_ups:
        lines += ["No session-specific follow-ups for this session.", ""]
    for q in guide.follow_ups:
        lines += _render_question(q)
    lines += [f"_{guide.version}_", ""]
    return "\n".join(lines)


def _render_question(q: GuideQuestion) -> list[str]:
    title = DIMENSION_LABELS.get(q.dimension, q.dimension)
    out = [f"### {q.id}. {title}", "", f"**Ask:** {q.ask}", ""]
    out += [f"- Follow-up: {f}" for f in q.follow_ups]
    if q.listen_for:
        out += ["", "Listen for:"]
        out += [f"- {x}" for x in q.listen_for]
    if q.rationale:
        cite = f" [{', '.join(q.evidence_ids)}]" if q.evidence_ids else ""
        out += ["", f"> Interviewer only, do not read aloud: {q.rationale}{cite}"]
    out.append("")
    return out


_NOTES = (
    "Ask every candidate the core questions, in this order, so answers can be compared fairly.",
    "Session follow-ups refer to moments in this candidate's session. Use them after the "
    "core questions; skip any that the candidate has already answered.",
    "Do not tell the candidate how the session was scored, or that some agent replies or "
    "system changes were planned in advance.",
    "The listen-for points describe what to take notes on. They are not a pass mark, and "
    "this guide does not recommend a hiring decision.",
)
_NO_EVIDENCE_NOTE = (
    "This session has no evidence catalogue (it was scored before the interview guide "
    "existed), so only the core questions are shown."
)


def build_interview_guide(
    fp: OrchestraFingerprint, *, now: datetime | None = None
) -> InterviewGuide:
    """Build the interview guide for one fingerprint. Deterministic apart from
    ``generated_at``."""
    core = [
        GuideQuestion(
            id=f"C{n}",
            kind="core",
            dimension=dim,
            ask=ask,
            follow_ups=list(fu),
            listen_for=list(lf),
        )
        for n, (dim, ask, fu, lf) in enumerate(_CORE, start=1)
    ]
    evidence = fp.evidence
    chosen = _candidates(evidence)[:MAX_PROBES]
    # Interviewers follow the session in time order.
    chosen.sort(key=lambda q: (q.at_sec is None, q.at_sec or 0.0))
    for n, q in enumerate(chosen, start=1):
        q.id = f"F{n}"

    notes = list(_NOTES)
    if not evidence:
        notes.append(_NO_EVIDENCE_NOTE)
    guide = InterviewGuide(
        session_id=fp.session_id,
        scenario_id=fp.scenario_id,
        generated_at=now or datetime.now(UTC),
        evidence_version=fp.evidence_version,
        core=core,
        follow_ups=chosen,
        notes=notes,
    )
    guide.markdown = _render(guide)
    return guide
