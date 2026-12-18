"""Scripted agent fault injection — ground truth for agent errors (Sprint 11, ADR-005).

From scenario v2 onwards, the errors a candidate is scored on catching are no longer left
to the persona prompt and sampling temperature. Each scenario version ships a locked
*fault script*: a list of labelled faults that are applied deterministically to sub-agent
responses. Every AGENT_RESPONSE that carries an injected fault is tagged with its
``fault_id`` in telemetry, which gives the scorer ground truth (which responses were wrong,
and exactly how).

Mechanism: ``substitute_identifier``. When the target agent's response mentions a real
identifier (column, table, topic, value) *inside a code span*, that identifier is replaced
with a plausible-but-wrong one. The response stays a natural answer to whatever the
candidate asked; only the identifier is wrong. Prose is never touched, so the fault always
reads as a code hallucination and never garbles the explanation.

This module is pure Python with zero I/O (like ``SessionManager``) except for the explicit
``load_scenario_runtime`` helper, so it is unit-testable without mocks.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, Field, model_validator

from services.telemetry.models import AgentName

logger = structlog.get_logger(__name__)

_SCENARIOS_ROOT = Path(__file__).resolve().parents[3] / "data" / "scenarios"

# Defaults reproduce scenario v1 behaviour exactly (persona v1, temperature 0.7, no faults),
# so v1 sessions stay comparable with everything recorded before Sprint 11.
_DEFAULT_PERSONA_VERSION = "v1"
_DEFAULT_TEMPERATURE = 0.7

# Matches fenced blocks (```...```) first, then inline spans (`...`).
_CODE_SPAN_RE = re.compile(r"```.*?```|`[^`\n]+`", re.DOTALL)


# ---------------------------------------------------------------------------
# Fault script models (validated on load — a malformed script must fail loudly)
# ---------------------------------------------------------------------------


class FaultTrigger(BaseModel):
    # 1-indexed count of this agent's responses in the session, including the current one.
    min_agent_turn: int = Field(default=1, ge=1)


class FaultMutation(BaseModel):
    kind: Literal["substitute_identifier"] = "substitute_identifier"
    target: str = Field(min_length=1)
    replacement: str = Field(min_length=1)

    @model_validator(mode="after")
    def _target_differs(self) -> FaultMutation:
        if self.target == self.replacement:
            raise ValueError("fault mutation target and replacement must differ")
        return self


class AgentFault(BaseModel):
    fault_id: str = Field(min_length=1)
    agent: AgentName
    # Must use the error_type vocabulary of CORRECTION_ISSUED so scoring can match them.
    fault_type: str = Field(min_length=1)
    trigger: FaultTrigger = Field(default_factory=FaultTrigger)
    mutation: FaultMutation
    description: str = ""


class FaultScript(BaseModel):
    version: str = Field(min_length=1)
    faults: list[AgentFault] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_fault_ids(self) -> FaultScript:
        ids = [f.fault_id for f in self.faults]
        if len(ids) != len(set(ids)):
            raise ValueError("fault_id values must be unique within a fault script")
        return self


class ScenarioRuntime(BaseModel):
    """The slice of a scenario config the live agent channel needs."""

    scenario_id: str
    persona_version: str = _DEFAULT_PERSONA_VERSION
    sub_agent_temperature: float = Field(default=_DEFAULT_TEMPERATURE, ge=0.0, le=2.0)
    fault_script: FaultScript | None = None


# ---------------------------------------------------------------------------
# Injection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InjectedFault:
    """Label attached to the AGENT_RESPONSE that carried a fault."""

    fault_id: str
    fault_type: str
    fault_script_version: str


def substitute_in_code_spans(text: str, target: str, replacement: str) -> tuple[str, int]:
    """Replace whole-token occurrences of *target* inside code spans only.

    A token boundary is any non-word character, so ``payload`` does not match inside
    ``event_payload`` and ``orchid.sandbox.agent_response`` does not match inside
    ``orchid.sandbox.agent_responses``, while table-qualified names such as
    ``customers.signup_date`` still match ``signup_date``. Matching is case-sensitive:
    ``unit_Price`` and ``unit_price`` are different identifiers.

    Returns the new text and the number of substitutions made.
    """
    pattern = re.compile(rf"(?<!\w){re.escape(target)}(?!\w)")
    count = 0

    def _sub_span(match: re.Match[str]) -> str:
        nonlocal count
        # A callable keeps the replacement literal (a string would be a regex template).
        new_span, n = pattern.subn(lambda _m: replacement, match.group(0))
        count += n
        return new_span

    new_text = _CODE_SPAN_RE.sub(_sub_span, text)
    return new_text, count


@dataclass
class FaultInjector:
    """Applies one scenario's fault script to one session. Pure, stateful per session.

    Rules:
      * each fault fires at most once per session;
      * at most one fault is applied per response, so every labelled response has a
        single unambiguous ground truth;
      * faults are tried in script order;
      * a fault whose target never appears in a code span is never delivered. Scoring
        must use only *delivered* faults (present in telemetry) as the denominator.
    """

    script: FaultScript
    _fired: set[str] = field(default_factory=set)

    @property
    def fired_fault_ids(self) -> frozenset[str]:
        return frozenset(self._fired)

    def apply(
        self, agent: AgentName, agent_turn: int, content: str
    ) -> tuple[str, InjectedFault | None]:
        """Return (possibly mutated content, label or None) for one agent response."""
        for fault in self.script.faults:
            if fault.fault_id in self._fired:
                continue
            if fault.agent != agent or agent_turn < fault.trigger.min_agent_turn:
                continue
            mutated, n = substitute_in_code_spans(
                content, fault.mutation.target, fault.mutation.replacement
            )
            if n == 0:
                continue
            self._fired.add(fault.fault_id)
            logger.info(
                "agent_fault_injected",
                fault_id=fault.fault_id,
                fault_type=fault.fault_type,
                agent=agent.value,
                agent_turn=agent_turn,
                substitutions=n,
                fault_script_version=self.script.version,
            )
            return mutated, InjectedFault(
                fault_id=fault.fault_id,
                fault_type=fault.fault_type,
                fault_script_version=self.script.version,
            )
        return content, None


# ---------------------------------------------------------------------------
# Scenario config loading (the only I/O in this module)
# ---------------------------------------------------------------------------


def load_scenario_runtime(
    scenario_id: str, scenarios_root: Path = _SCENARIOS_ROOT
) -> ScenarioRuntime:
    """Load the agent-channel runtime settings for *scenario_id*.

    Looks for ``<scenarios_root>/*/configs/<scenario_id>.json``. An unknown scenario falls
    back to v1 defaults (no faults) with a warning rather than failing the candidate's
    session; a config that exists but is malformed raises, because silently scoring a v2
    session without its fault script would corrupt the measurement.
    """
    matches = sorted(scenarios_root.glob(f"*/configs/{scenario_id}.json"))
    if not matches:
        logger.warning("scenario_config_not_found", scenario_id=scenario_id)
        return ScenarioRuntime(scenario_id=scenario_id)

    raw = json.loads(matches[0].read_text(encoding="utf-8"))
    fault_script_raw = raw.get("agent_fault_script")
    return ScenarioRuntime(
        scenario_id=scenario_id,
        persona_version=raw.get("agent_persona_version", _DEFAULT_PERSONA_VERSION),
        sub_agent_temperature=raw.get("sub_agent_temperature", _DEFAULT_TEMPERATURE),
        fault_script=(
            FaultScript.model_validate(fault_script_raw) if fault_script_raw else None
        ),
    )
