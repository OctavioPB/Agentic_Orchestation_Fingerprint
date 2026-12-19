"""Session evidence catalogue for the grounded narrative report (Sprint 19, ADR-015).

The report writer may only make claims it can cite. This module turns a session into a
numbered list of citable facts — scores, scripted faults, corrections, the injected
chaos fault and the first response to it, verification habits, outcome checks, phase
shares — each tied to the ``event_id`` values behind it.

Labels are built from structured fields only (event types, agent names, ids, times,
scores). Text the candidate typed (prompts, commands) never enters the catalogue, so it
cannot carry instructions or secrets into the report writer. Identifiers taken from
events are validated against narrow patterns before they are used in a label.

``EVIDENCE_VERSION`` changes when the catalogue's content or ids change.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from datetime import datetime

from services.evaluator.agents.faults import FaultScript
from services.evaluator.fingerprint import DimensionResult, EvidenceItem, StrategyMap
from services.evaluator.process import action_sequence, verification_units
from services.evaluator.scoring import extract_session_evidence

EVIDENCE_VERSION = "evidence-1"

DIMENSION_LABELS = {
    "efficiency_ratio": "Efficiency vs the AI alone",
    "trust_calibration": "Trust calibration",
    "correction_velocity": "Correction velocity",
    "decomposition_score": "Task decomposition",
    "chaos_resilience": "Chaos resilience",
    "verification": "Verification",
}

_AGENT_RE = re.compile(r"^[A-Z]{2,12}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,60}$")
_MAX_CORRECTIONS = 20
_MAX_IDS = 40
_MAX_TRACE = 8

_ACTION_WORDS = {
    "inspect": "inspected the system",
    "test": "ran a test",
    "run_ok": "ran a command that succeeded",
    "run_fail": "ran a command that failed",
    "mutate": "changed the system",
    "correct": "corrected an agent",
    "ask": "asked an agent a question",
    "instruct": "instructed an agent",
}


def _parse(ts: object) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _safe(value: object, pattern: re.Pattern[str] = _TOKEN_RE) -> str | None:
    return value if isinstance(value, str) and pattern.match(value) else None


def clock(seconds: float | None) -> str:
    """Session clock, m:ss (minutes may exceed 59)."""
    if seconds is None:
        return "?"
    total = max(int(round(seconds)), 0)
    return f"{total // 60}:{total % 60:02d}"


def _numeric(details: dict[str, object]) -> dict[str, float | int | str | None]:
    return {
        k: v for k, v in details.items() if isinstance(v, int | float) and not isinstance(v, bool)
    }


class _Catalogue:
    def __init__(self, start: datetime | None) -> None:
        self.items: list[EvidenceItem] = []
        self.start = start

    def offset(self, at: datetime | None) -> float | None:
        if at is None or self.start is None:
            return None
        return round((at - self.start).total_seconds(), 1)

    def add(self, kind: str, label: str, **kw: object) -> EvidenceItem:
        item = EvidenceItem(
            id=f"E{len(self.items) + 1}",
            kind=kind,
            label=label,  # type: ignore[arg-type]
            **kw,
        )  # type: ignore[arg-type]
        self.items.append(item)
        return item


def _score_label(name: str, r: DimensionResult) -> str:
    title = DIMENSION_LABELS.get(name, name)
    if r.status == "insufficient_evidence" or r.value is None:
        why = f": {r.reason}" if r.reason else ""
        return f"{title}: not enough evidence in this session{why}"
    label = f"{title}: {r.value:.2f}"
    if r.ci_low is not None and r.ci_high is not None:
        label += f" (90% interval {r.ci_low:.2f}–{r.ci_high:.2f})"
    if r.n_evidence:
        label += f", from {r.n_evidence} pieces of evidence"
    return label


def build_evidence(
    events: Sequence[dict],
    score_details: dict[str, DimensionResult],
    *,
    fault_script: FaultScript | None = None,
    strategy: StrategyMap | None = None,
    reasoning_trace: Sequence[str] = (),
    style_cluster: str | None = None,
) -> list[EvidenceItem]:
    """Number every citable fact about the session. Deterministic for a given input."""
    events = sorted(events, key=lambda e: str(e.get("timestamp", "")))
    started = next((e for e in events if e.get("event_type") == "SCENARIO_STARTED"), None)
    start = _parse((started or (events[0] if events else {})).get("timestamp"))
    cat = _Catalogue(start)

    # 1. Scores — one item per dimension, in a fixed order.
    for name in DIMENSION_LABELS:
        r = score_details.get(name)
        if r is None:
            continue
        score_facts: dict[str, float | int | str | None] = {
            "value": r.value,
            "ci_low": r.ci_low,
            "ci_high": r.ci_high,
            "n_evidence": r.n_evidence,
            "status": r.status,
            "dimension": name,
        }
        score_facts.update({f"detail_{k}": v for k, v in _numeric(r.details).items()})
        cat.add("score", _score_label(name, r), facts=score_facts)

    # 2. Session length.
    ended = next((e for e in reversed(events) if e.get("event_type") == "SCENARIO_ENDED"), None)
    if ended is not None:
        dur = cat.offset(_parse(ended.get("timestamp")))
        if dur is not None:
            cat.add(
                "session",
                f"The session lasted {clock(dur)} (m:ss)",
                event_ids=[str(ended.get("event_id", ""))],
                at_sec=dur,
                facts={"duration_sec": dur, "duration_min": round(dur / 60, 1)},
            )

    # 3. Prompts sent, per agent (counts only — never the prompt text).
    prompts = [e for e in events if e.get("event_type") == "PROMPT_SENT"]
    if prompts:
        per_agent = Counter(
            _safe((e.get("payload") or {}).get("agent"), _AGENT_RE) or "an agent" for e in prompts
        )
        split = ", ".join(f"{a} {n}" for a, n in sorted(per_agent.items()))
        cat.add(
            "prompts",
            f"The candidate sent {len(prompts)} prompts ({split})",
            event_ids=[str(e.get("event_id", "")) for e in prompts][:_MAX_IDS],
            facts={"prompts": len(prompts), **{f"to_{a}": n for a, n in per_agent.items()}},
        )

    # 4. Scripted faults: caught or not, and how fast.
    corrections = [e for e in events if e.get("event_type") == "CORRECTION_ISSUED"]
    if fault_script is not None:
        sev = extract_session_evidence(list(events), fault_script)
        # Fault ids never reach the report writer (they would reveal the fault script);
        # faults are described by agent and time only.
        for fe in sev.faults:
            agent = _safe(fe.agent, _AGENT_RE) or "an agent"
            at = cat.offset(fe.delivered_at)
            ids = list(fe.response_ids)
            catching = [
                str(c.get("event_id", ""))
                for c in corrections
                if (c.get("payload") or {}).get("original_event_id") in fe.response_ids
            ]
            facts: dict[str, float | int | str | None]
            if fe.caught and fe.delivered_at is not None and fe.first_correction_at is not None:
                delay = round((fe.first_correction_at - fe.delivered_at).total_seconds(), 1)
                label = (
                    f"A scripted agent error in {agent}'s reply at {clock(at)} was "
                    f"caught {delay:g} seconds later"
                )
                facts = {"caught": 1, "seconds_to_catch": delay, "at_sec": at}
            else:
                label = f"A scripted agent error in {agent}'s reply at {clock(at)} was not caught"
                facts = {"caught": 0, "at_sec": at}
            facts["agent"] = agent if agent != "an agent" else None
            cat.add("fault", label, event_ids=(ids + catching)[:_MAX_IDS], at_sec=at, facts=facts)
        if sev.false_alarm_response_ids:
            n = len(sev.false_alarm_response_ids)
            cat.add(
                "false_alarms",
                f"The candidate corrected {n} agent replies that carried no scripted fault",
                event_ids=sorted(sev.false_alarm_response_ids)[:_MAX_IDS],
                facts={"false_alarms": n, "noise_responses": len(sev.noise_response_ids)},
            )

    # 5. Corrections (first few, in time order).
    for c in corrections[:_MAX_CORRECTIONS]:
        payload = c.get("payload") or {}
        at = cat.offset(_parse(c.get("timestamp")))
        agent = _safe(payload.get("agent"), _AGENT_RE)
        kind = _safe(payload.get("error_type"))
        label = f"Correction at {clock(at)}"
        if agent:
            label += f" to {agent}"
        if kind:
            label += f" ({kind.replace('_', ' ')})"
        ids = [str(c.get("event_id", ""))]
        if _safe(payload.get("original_event_id")):
            ids.append(str(payload["original_event_id"]))
        cat.add("correction", label, event_ids=ids, at_sec=at, facts={"at_sec": at, "agent": agent})

    # 6. Injected chaos and the first candidate action after it.
    actions = action_sequence(list(events))
    for k in (e for e in events if e.get("event_type") == "CHAOS_INJECTED"):
        ts = _parse(k.get("timestamp"))
        at = cat.offset(ts)
        ctype = _safe((k.get("payload") or {}).get("chaos_type")) or "an operational"
        cat.add(
            "chaos",
            f"{ctype} fault injected at {clock(at)}",
            event_ids=[str(k.get("event_id", ""))],
            at_sec=at,
            facts={"at_sec": at},
        )
        nxt = next((a for a in actions if ts is not None and a.at > ts), None)
        if nxt is not None and ts is not None:
            lag = round((nxt.at - ts).total_seconds(), 1)
            cat.add(
                "first_response",
                f"First action after the injected fault: {_ACTION_WORDS[nxt.symbol]}, "
                f"{lag:g} seconds later",
                event_ids=[nxt.event_id],
                at_sec=cat.offset(nxt.at),
                facts={"seconds_after_chaos": lag},
            )

    # 7. Verification habit.
    units = verification_units(list(events))
    for kind, noun in (("agent_output", "agent replies"), ("own_change", "own changes")):
        mine = [u for u in units if u.kind == kind]
        if not mine:
            continue
        checked = [u for u in mine if u.verified]
        cat.add(
            "verification",
            f"Checked {len(checked)} of {len(mine)} {noun} before moving on",
            event_ids=[u.event_id for u in checked][:_MAX_IDS],
            facts={
                "checked": len(checked),
                "total": len(mine),
                "share_pct": round(100 * len(checked) / len(mine)),
            },
        )

    # 8. Outcome checks.
    for o in (e for e in events if e.get("event_type") == "OUTCOME_CHECKED"):
        payload = o.get("payload") or {}
        check = _safe(payload.get("check_id")) or "an outcome check"
        result = "passed" if payload.get("passed") else "failed"
        cat.add(
            "outcome",
            f"Outcome check {check} {result} after the session",
            event_ids=[str(o.get("event_id", ""))],
            facts={"passed": int(bool(payload.get("passed")))},
        )

    # 9. Phase shares (strategy map).
    if strategy is not None and strategy.phase_share:
        shares = {p: round(100 * v) for p, v in strategy.phase_share.items()}
        text = ", ".join(f"{p} {v}%" for p, v in sorted(shares.items(), key=lambda kv: -kv[1]))
        cat.add(
            "phases",
            f"Share of actions per incident phase: {text}",
            facts={f"{p}_pct": v for p, v in shares.items()} | {"actions": strategy.n_actions},
        )

    # 10. Judgements, not observations: the style classification and the Shadow Agent's
    # reconstruction of the candidate's reasoning.
    if style_cluster:
        cat.add("judge", f"Style classification: {_safe(style_cluster) or 'unclassified'}")
    for line in list(reasoning_trace)[:_MAX_TRACE]:
        text = " ".join(str(line).split())[:240]
        if text:
            cat.add("judge", f"Shadow Agent reconstruction: {text}")

    return cat.items
