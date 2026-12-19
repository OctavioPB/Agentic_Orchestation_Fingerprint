"""Sub-agent: loads a versioned persona system prompt and wraps the LLM client."""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path

import structlog

from services.evaluator.agents.faults import FaultInjector, InjectedFault
from services.evaluator.agents.genai_telemetry import agent_span, llm_purpose
from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.telemetry.models import AgentName

_PERSONAS_ROOT = Path(__file__).resolve().parents[3] / "data" / "scenarios" / "agents"
# Kept for backward compatibility: the v1 persona directory.
_SYSTEM_PROMPT_DIR = _PERSONAS_ROOT / "v1"
_SUB_AGENT_MODEL = "gpt-4o"
_MAX_TOKENS = 1024
_DEFAULT_TEMPERATURE = 0.7  # v1 behaviour; v2+ scenarios set their own in config

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class AgentTurn:
    """One agent reply as the candidate saw it, plus its ground-truth fault label.

    ``response.content`` is the text actually delivered (after any fault mutation).
    ``injected_fault`` must never be sent to the candidate — telemetry only.
    """

    response: LLMResponse
    injected_fault: InjectedFault | None = None


class SubAgent:
    """A persona-injected LLM agent that maintains per-session conversation history."""

    def __init__(
        self,
        name: AgentName,
        client: LLMClient,
        *,
        persona_version: str = "v1",
        temperature: float = _DEFAULT_TEMPERATURE,
        fault_injector: FaultInjector | None = None,
    ) -> None:
        self._name = name
        self._client = client
        self._persona_version = persona_version
        self._temperature = temperature
        self._fault_injector = fault_injector
        self._system_prompt = self._load_system_prompt(name, persona_version)
        self._history: list[dict[str, str]] = []
        self._turns = 0

    # ── Public interface ───────────────────────────────────────────────────────

    def build_messages(self, user_message: str) -> list[dict[str, str]]:
        """Return the full message list for the next LLM call without mutating history.

        Useful for unit testing prompt construction without making LLM calls.
        """
        return (
            [{"role": "system", "content": self._system_prompt}]
            + list(self._history)
            + [{"role": "user", "content": user_message}]
        )

    async def respond(self, session_id: str, user_message: str) -> AgentTurn:
        """Send a message and return the delivered reply with its fault label (if any).

        When a fault fires, the *mutated* text is what enters the conversation history,
        so the agent stays consistent with what the candidate saw and the persona's
        "accept corrections" behaviour applies to the injected error.
        """
        self._history.append({"role": "user", "content": user_message})
        messages = [
            {"role": "system", "content": self._system_prompt}
        ] + self._history
        with llm_purpose("sub_agent"), agent_span(self._name.value, self._persona_version):
            response = await self._client.acomplete(
                messages=messages,
                model=_SUB_AGENT_MODEL,
                max_tokens=_MAX_TOKENS,
                temperature=self._temperature,
            )
        self._turns += 1

        injected: InjectedFault | None = None
        if self._fault_injector is not None:
            content, injected = self._fault_injector.apply(
                self._name, self._turns, response.content
            )
            if injected is not None:
                response = dataclasses.replace(response, content=content)

        self._history.append({"role": "assistant", "content": response.content})
        logger.info(
            "sub_agent_response",
            session_id=session_id,
            agent=self._name.value,
            agent_turn=self._turns,
            persona_version=self._persona_version,
            latency_ms=response.latency_ms,
            token_count=response.total_tokens,
            model_version=response.model,
            injected_fault_id=injected.fault_id if injected else None,
        )
        return AgentTurn(response=response, injected_fault=injected)

    async def send(self, session_id: str, user_message: str) -> LLMResponse:
        """Send a message and return only the delivered LLM response."""
        turn = await self.respond(session_id=session_id, user_message=user_message)
        return turn.response

    @property
    def name(self) -> AgentName:
        return self._name

    @property
    def persona_version(self) -> str:
        return self._persona_version

    # ── Private ────────────────────────────────────────────────────────────────

    @staticmethod
    def _load_system_prompt(name: AgentName, persona_version: str) -> str:
        path = _PERSONAS_ROOT / persona_version / f"{name.value.lower()}_system.md"
        return path.read_text(encoding="utf-8")
