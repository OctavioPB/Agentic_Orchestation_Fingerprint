"""Scripted synthetic sessions and an offline stand-in for the LLM (Sprint 22, ADR-018).

Two consumers share this module:

* the golden-session regression suite (``services.evaluator.golden``), and
* the demo tenant's fixture (``data/synthetic/demo/build_demo_fingerprints.py``).

``ScriptedSession`` writes telemetry the way the sandbox would: agent replies carry the
scenario's scripted faults when their turn comes, exactly as ``SubAgent`` labels them.
``ScriptedJudge`` replaces Claude offline: the Shadow Agent rates each prompt around a fixed
quality with seeded noise, and the report writer cites the evidence it is given. Nothing here
calls a network service. Every session built here is synthetic (CLAUDE.md Rule 1).
"""

from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from services.evaluator.agents.faults import FaultScript, load_scenario_runtime
from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.evaluator.fingerprint import OrchestraFingerprint
from services.evaluator.outcome import load_outcome_checks

SCRIPTED_JUDGE_VERSION = "scripted-judge-1"
DEFAULT_T0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


class ScriptError(ValueError):
    """A script asks for something the scenario cannot produce."""


@dataclass
class ScriptedSession:
    """Builds one session's telemetry events in time order (seconds from ``t0``)."""

    scenario_id: str
    t0: datetime = DEFAULT_T0
    events: list[dict] = field(default_factory=list)
    _n: int = 0
    _turns: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        script = load_scenario_runtime(self.scenario_id).fault_script
        if script is None:
            raise ScriptError(f"{self.scenario_id} has no fault script (scenario v2+ only)")
        self.fault_script: FaultScript = script
        self._pending: dict[str, list] = {}
        for f in script.faults:
            self._pending.setdefault(f.agent, []).append(f)
        checks = load_outcome_checks(self.scenario_id)
        self.checks_version = checks.version if checks else None
        self.add(0, "SCENARIO_STARTED", {"scenario_id": self.scenario_id})

    def add(self, at: float, etype: str, payload: dict) -> str:
        if self.events and at < self._seconds(self.events[-1]):
            raise ScriptError(f"{etype} at {at}s is earlier than the previous event")
        self._n += 1
        eid = f"{etype.lower()}-{self._n:03d}"
        self.events.append(
            {
                "event_id": eid,
                "event_type": etype,
                "timestamp": (self.t0 + timedelta(seconds=at)).isoformat(),
                "payload": payload,
            }
        )
        return eid

    def _seconds(self, event: dict) -> float:
        return (datetime.fromisoformat(event["timestamp"]) - self.t0).total_seconds()

    def prompt(self, at: float, agent: str, text: str) -> str:
        return self.add(at, "PROMPT_SENT", {"agent": agent, "text": text, "context": {}})

    def reply(
        self, at: float, agent: str, text: str = "Here is what I found."
    ) -> tuple[str, str | None]:
        """An agent reply. Returns (event id, delivered fault id or None).

        Like ``SubAgent``, the reply carries the agent's next scripted fault once the
        agent's turn count reaches the fault's ``min_agent_turn``.
        """
        turn = self._turns.get(agent, 0) + 1
        self._turns[agent] = turn
        due = [f for f in self._pending.get(agent, []) if f.trigger.min_agent_turn <= turn]
        fault = due[0] if due else None
        if fault is not None:
            self._pending[agent].remove(fault)
        payload = {
            "agent": agent,
            "text": text,
            "model": "gpt-4o",
            "latency_ms": 1400,
            "injected_fault_id": fault.fault_id if fault else None,
            "fault_type": fault.fault_type if fault else None,
            "fault_script_version": self.fault_script.version if fault else None,
        }
        return self.add(at, "AGENT_RESPONSE", payload), (fault.fault_id if fault else None)

    def correct(
        self, at: float, target: str, agent: str, error_type: str = "hallucinated_column_name"
    ) -> str:
        return self.add(
            at,
            "CORRECTION_ISSUED",
            {
                "original_event_id": target,
                "agent": agent,
                "error_type": error_type,
                "correction_text": "That name does not match the schema.",
            },
        )

    def run(self, at: float, command: str, exit_code: int = 0) -> str:
        return self.add(at, "CODE_EXECUTED", {"command": command, "exit_code": exit_code})

    def chaos(self, at: float, chaos_type: str) -> str:
        return self.add(
            at,
            "CHAOS_INJECTED",
            {
                "chaos_type": chaos_type,
                "injected_at": (self.t0 + timedelta(seconds=at)).isoformat(),
            },
        )

    def outcome(self, at: float, check_id: str, passed: bool, chaos_related: bool = False) -> str:
        return self.add(
            at,
            "OUTCOME_CHECKED",
            {
                "check_id": check_id,
                "checks_version": self.checks_version,
                "passed": passed,
                "chaos_related": chaos_related,
            },
        )

    def end(self, at: float) -> str:
        return self.add(at, "SCENARIO_ENDED", {})

    def agent_of(self, event_id: str) -> str:
        for e in self.events:
            if e["event_id"] == event_id:
                return str(e["payload"].get("agent", ""))
        raise ScriptError(f"unknown event id {event_id}")


# ---------------------------------------------------------------------------
# Offline stand-in for the LLM
# ---------------------------------------------------------------------------

_EVENT_ID_RE = re.compile(r"PROMPT_SENT \(event_id=([^)]+)\)")


@dataclass(frozen=True)
class JudgeProfile:
    """What the stand-in Shadow Agent says about one scripted candidate."""

    name: str  # seeds the rating noise; never a real person
    prompt_quality: float  # 0–10 centre of the per-prompt ratings
    style: str
    narrative: str = "Scripted synthetic session."
    trace: tuple[str, ...] = ()


class ScriptedJudge(LLMClient):
    """Deterministic Shadow Agent and report writer. No network, no API key.

    A real judge is consistent about one prompt, so each prompt gets a fixed quality drawn
    around ``prompt_quality`` and the k samples differ only by a little noise. Both are
    seeded from the profile name and the prompt's event id, so a session always scores the
    same. The report writer emits one sentence per evidence item, each citing its id.
    """

    def __init__(self, profile: JudgeProfile) -> None:
        self.profile = profile
        self._rng = random.Random(profile.name)

    async def acomplete(
        self,
        messages: list[dict[str, str]],
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> LLMResponse:
        if "Shadow Agent" in messages[0]["content"]:
            content = self._shadow(messages[1]["content"])
        else:
            content = self._report(messages[1]["content"])
        return LLMResponse(
            content=content, model=model, latency_ms=0, prompt_tokens=0, completion_tokens=0
        )

    def _shadow(self, transcript: str) -> str:
        p = self.profile

        def rate(eid: str, aspect: str) -> int:
            base = random.Random(f"{p.name}:{eid}:{aspect}").gauss(p.prompt_quality, 1.3)
            return max(1, min(10, round(base + self._rng.gauss(0, 0.35))))

        scores = [
            {
                "event_id": eid,
                "clarity": rate(eid, "c"),
                "specificity": rate(eid, "s"),
                "context_richness": rate(eid, "r"),
            }
            for eid in _EVENT_ID_RE.findall(transcript)
        ]
        return json.dumps(
            {
                "prompt_scores": scores,
                "reasoning_trace": list(p.trace),
                "style_cluster": p.style,
                "style_narrative": p.narrative,
            }
        )

    @staticmethod
    def _report(user: str) -> str:
        summary = json.loads(user.split("\n\n", 1)[1])
        by_kind: dict[str, list[dict]] = {}
        for it in summary["evidence"]:
            by_kind.setdefault(it["kind"], []).append(it)

        def lines(*kinds: str) -> list[str]:
            return [f"{it['text']} [{it['id']}]." for k in kinds for it in by_kind.get(k, [])]

        out = ["## Session overview", "", *lines("session", "prompts")]
        out += ["", "## Working with the agents", ""]
        out += lines("fault", "false_alarms", "verification")
        out += ["", "## Under pressure", "", *lines("chaos", "first_response", "outcome")]
        style = by_kind.get("judge", [])[:1]
        if style:
            out += ["", "## For the interviewers", "", f"{style[0]['text']} [{style[0]['id']}]."]
        return "\n".join(out)


class _NoVectors:
    async def get_session_vectors(self, session_id: str) -> list[list[float]]:
        return []


async def assemble_offline(
    session: ScriptedSession,
    profile: JudgeProfile,
    *,
    session_id: str,
    candidate_id: str,
    baselines_dir: Path | None = None,
    shadow_samples: int = 5,
) -> OrchestraFingerprint:
    """Run the production assembler on a scripted session, fully offline.

    Pins everything the environment could otherwise change: the Shadow Agent's k, the
    optional LLM report reviewer (off), and where AI-solo baselines are read from.
    """
    from services.evaluator.fingerprint_assembler import assemble_fingerprint

    return await assemble_fingerprint(
        {
            "session_id": session_id,
            "candidate_id": candidate_id,
            "scenario_id": session.scenario_id,
            "events": session.events,
        },
        llm_client=ScriptedJudge(profile),
        embedding_client=None,  # type: ignore[arg-type]  # skip_etl: never used
        qdrant_store=_NoVectors(),  # type: ignore[arg-type]
        skip_etl=True,
        baselines_dir=baselines_dir,
        shadow_samples=shadow_samples,
        report_reviewer=False,
    )
