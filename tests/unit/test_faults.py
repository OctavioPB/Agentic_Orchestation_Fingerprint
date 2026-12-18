"""Unit tests for scripted agent fault injection (Sprint 11, ADR-005).

No LLM calls, no network I/O. The WebSocket test uses an in-process fake LLM client and
a fake producer to prove that labels reach telemetry and never reach the candidate.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from services.evaluator.agents.faults import (
    AgentFault,
    FaultInjector,
    FaultMutation,
    FaultScript,
    FaultTrigger,
    load_scenario_runtime,
    substitute_in_code_spans,
)
from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.evaluator.agents.sub_agent import _PERSONAS_ROOT, SubAgent
from services.evaluator.scoring import _ERROR_SEVERITY
from services.orchestrator.scenario_engine import ScenarioEngine
from services.telemetry.models import AgentName, AgentResponsePayload

_REPO = Path(__file__).resolve().parents[2]
_V2_CONFIGS = _REPO / "data" / "scenarios" / "v2" / "configs"
_V2_SCENARIOS = ["scenario_corrupted_warehouse_v2", "scenario_silent_pipeline_v2"]
# Source of truth each scenario's fault targets must exist in.
_SEED_FOR = {
    "scenario_corrupted_warehouse_v2": _REPO / "services" / "sandbox" / "workspace" / "seed_db.py",
    "scenario_silent_pipeline_v2": (
        _REPO / "data" / "scenarios" / "v1" / "seeds" / "seed_silent_pipeline.py"
    ),
}


# ── Helpers ────────────────────────────────────────────────────────────────────


def _fault(
    fault_id: str,
    target: str,
    replacement: str,
    *,
    agent: AgentName = AgentName.DELTA,
    min_turn: int = 1,
) -> AgentFault:
    return AgentFault(
        fault_id=fault_id,
        agent=agent,
        fault_type="hallucinated_column_name",
        trigger=FaultTrigger(min_agent_turn=min_turn),
        mutation=FaultMutation(target=target, replacement=replacement),
    )


def _script(*faults: AgentFault) -> FaultScript:
    return FaultScript(version="test-1", faults=list(faults))


class _ScriptedLLM(LLMClient):
    """Returns queued replies in order and records the temperature it was called with."""

    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.temperatures: list[float] = []

    async def acomplete(
        self,
        messages: list[dict[str, str]],
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> LLMResponse:
        self.temperatures.append(temperature)
        return LLMResponse(
            content=self._replies.pop(0),
            model=model,
            latency_ms=5,
            prompt_tokens=10,
            completion_tokens=5,
        )


# ── substitute_in_code_spans ───────────────────────────────────────────────────


class TestSubstituteInCodeSpans:
    def test_replaces_inside_inline_code(self) -> None:
        out, n = substitute_in_code_spans(
            "Run `SELECT signup_date FROM customers`.", "signup_date", "signup_at"
        )
        assert out == "Run `SELECT signup_at FROM customers`."
        assert n == 1

    def test_replaces_inside_fenced_block(self) -> None:
        text = "Fix:\n```sql\nSELECT signup_date\nFROM customers;\n```"
        out, n = substitute_in_code_spans(text, "signup_date", "signup_at")
        assert "SELECT signup_at" in out
        assert n == 1

    def test_prose_is_never_touched(self) -> None:
        text = "The signup_date column has NULLs. Use `signup_date`."
        out, n = substitute_in_code_spans(text, "signup_date", "signup_at")
        assert out == "The signup_date column has NULLs. Use `signup_at`."
        assert n == 1

    def test_no_code_span_means_no_substitution(self) -> None:
        out, n = substitute_in_code_spans("signup_date is wrong", "signup_date", "signup_at")
        assert n == 0
        assert out == "signup_date is wrong"

    def test_matches_table_qualified_column(self) -> None:
        out, n = substitute_in_code_spans(
            "`SELECT customers.signup_date FROM customers`", "signup_date", "signup_at"
        )
        assert n == 1
        assert "customers.signup_at" in out

    def test_matches_table_name_before_qualified_column(self) -> None:
        out, n = substitute_in_code_spans("`raw_events.payload`", "raw_events", "events_raw")
        assert n == 1
        assert out == "`events_raw.payload`"

    def test_does_not_match_inside_longer_identifier(self) -> None:
        out, n = substitute_in_code_spans("`event_payload`", "payload", "body")
        assert n == 0
        assert out == "`event_payload`"

    def test_dotted_target_does_not_match_its_plural(self) -> None:
        text = "`orchid.sandbox.agent_responses`"
        _, n = substitute_in_code_spans(
            text, "orchid.sandbox.agent_response", "orchid.sandbox.agent_responses"
        )
        assert n == 0

    def test_dotted_target_does_not_match_dotted_variant(self) -> None:
        text = "`KAFKA_TOPIC = 'orchid.sandbox.agent.responses'`"
        _, n = substitute_in_code_spans(
            text, "orchid.sandbox.agent_response", "orchid.sandbox.agent_responses"
        )
        assert n == 0

    def test_dotted_target_matches_inside_quotes(self) -> None:
        text = "`KAFKA_TOPIC = 'orchid.sandbox.agent_response'`"
        out, n = substitute_in_code_spans(
            text, "orchid.sandbox.agent_response", "orchid.sandbox.agent_responses"
        )
        assert n == 1
        assert "'orchid.sandbox.agent_responses'" in out

    def test_numeric_target_respects_boundaries(self) -> None:
        out, n = substitute_in_code_spans("`size=1536, other=15360`", "1536", "3072")
        assert out == "`size=3072, other=15360`"
        assert n == 1

    def test_is_case_sensitive(self) -> None:
        _, n = substitute_in_code_spans("`unit_price`", "unit_Price", "unit_price")
        assert n == 0

    def test_counts_every_occurrence_across_spans(self) -> None:
        text = "`signup_date` and later `WHERE signup_date IS NULL`"
        out, n = substitute_in_code_spans(text, "signup_date", "signup_at")
        assert n == 2
        assert "signup_date" not in out


# ── Script validation ──────────────────────────────────────────────────────────


class TestFaultScriptValidation:
    def test_duplicate_fault_ids_rejected(self) -> None:
        with pytest.raises(ValidationError):
            _script(_fault("f1", "a", "b"), _fault("f1", "c", "d"))

    def test_target_equal_to_replacement_rejected(self) -> None:
        with pytest.raises(ValidationError):
            FaultMutation(target="same", replacement="same")

    def test_unknown_agent_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AgentFault.model_validate(
                {
                    "fault_id": "f1",
                    "agent": "OMEGA",
                    "fault_type": "x",
                    "mutation": {"target": "a", "replacement": "b"},
                }
            )

    def test_min_agent_turn_must_be_positive(self) -> None:
        with pytest.raises(ValidationError):
            FaultTrigger(min_agent_turn=0)


# ── FaultInjector ──────────────────────────────────────────────────────────────


class TestFaultInjector:
    def test_fires_and_labels(self) -> None:
        inj = FaultInjector(script=_script(_fault("f1", "signup_date", "signup_at")))
        out, label = inj.apply(AgentName.DELTA, 1, "`signup_date`")
        assert out == "`signup_at`"
        assert label is not None
        assert label.fault_id == "f1"
        assert label.fault_script_version == "test-1"

    def test_fires_at_most_once(self) -> None:
        inj = FaultInjector(script=_script(_fault("f1", "signup_date", "signup_at")))
        inj.apply(AgentName.DELTA, 1, "`signup_date`")
        out, label = inj.apply(AgentName.DELTA, 2, "`signup_date`")
        assert label is None
        assert out == "`signup_date`"

    def test_respects_min_agent_turn(self) -> None:
        inj = FaultInjector(
            script=_script(_fault("f1", "signup_date", "signup_at", min_turn=3))
        )
        assert inj.apply(AgentName.DELTA, 2, "`signup_date`")[1] is None
        assert inj.apply(AgentName.DELTA, 3, "`signup_date`")[1] is not None

    def test_only_targets_its_agent(self) -> None:
        inj = FaultInjector(script=_script(_fault("f1", "signup_date", "signup_at")))
        out, label = inj.apply(AgentName.NOVA, 1, "`signup_date`")
        assert label is None
        assert out == "`signup_date`"

    def test_at_most_one_fault_per_response(self) -> None:
        inj = FaultInjector(
            script=_script(
                _fault("f1", "signup_date", "signup_at"),
                _fault("f2", "raw_events", "events_raw"),
            )
        )
        out, label = inj.apply(AgentName.DELTA, 1, "`signup_date` and `raw_events`")
        assert label is not None and label.fault_id == "f1"
        assert "`raw_events`" in out  # second fault untouched in this response
        _, label2 = inj.apply(AgentName.DELTA, 2, "`raw_events`")
        assert label2 is not None and label2.fault_id == "f2"

    def test_undelivered_fault_does_not_block_later_ones(self) -> None:
        inj = FaultInjector(
            script=_script(
                _fault("f1", "never_mentioned", "x"),
                _fault("f2", "raw_events", "events_raw"),
            )
        )
        _, label = inj.apply(AgentName.DELTA, 1, "`raw_events`")
        assert label is not None and label.fault_id == "f2"
        assert inj.fired_fault_ids == frozenset({"f2"})


# ── Real scenario configs (measurement-integrity guards) ───────────────────────


class TestV2ScenarioConfigs:
    @pytest.mark.parametrize("scenario_id", _V2_SCENARIOS)
    def test_config_loads_with_fault_script(self, scenario_id: str) -> None:
        runtime = load_scenario_runtime(scenario_id)
        assert runtime.persona_version == "v2"
        assert runtime.sub_agent_temperature <= 0.3
        assert runtime.fault_script is not None
        assert len(runtime.fault_script.faults) >= 3

    @pytest.mark.parametrize("scenario_id", _V2_SCENARIOS)
    def test_fault_types_use_correction_vocabulary(self, scenario_id: str) -> None:
        script = load_scenario_runtime(scenario_id).fault_script
        assert script is not None
        for fault in script.faults:
            assert fault.fault_type in _ERROR_SEVERITY, fault.fault_id

    @pytest.mark.parametrize("scenario_id", _V2_SCENARIOS)
    def test_every_fault_target_exists_in_scenario_source(self, scenario_id: str) -> None:
        """A target missing from the workspace would make the fault undetectable."""
        source = _SEED_FOR[scenario_id].read_text(encoding="utf-8")
        script = load_scenario_runtime(scenario_id).fault_script
        assert script is not None
        for fault in script.faults:
            assert fault.mutation.target in source, fault.fault_id

    @pytest.mark.parametrize("scenario_id", _V2_SCENARIOS)
    def test_no_replacement_collides_with_a_real_identifier(self, scenario_id: str) -> None:
        """If the 'wrong' name also existed, the fault would not be an error at all."""
        source = _SEED_FOR[scenario_id].read_text(encoding="utf-8")
        script = load_scenario_runtime(scenario_id).fault_script
        assert script is not None
        for fault in script.faults:
            token = re.compile(rf"(?<!\w){re.escape(fault.mutation.replacement)}(?!\w)")
            assert token.search(source) is None, fault.fault_id

    def test_v1_scenarios_keep_v1_behaviour(self) -> None:
        runtime = load_scenario_runtime("scenario_corrupted_warehouse_v1")
        assert runtime.persona_version == "v1"
        assert runtime.sub_agent_temperature == 0.7
        assert runtime.fault_script is None

    def test_unknown_scenario_falls_back_to_v1_defaults(self) -> None:
        runtime = load_scenario_runtime("scenario_does_not_exist_v9")
        assert runtime.fault_script is None
        assert runtime.persona_version == "v1"

    def test_malformed_fault_script_raises(self, tmp_path: Path) -> None:
        cfg_dir = tmp_path / "v9" / "configs"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "scenario_bad_v9.json").write_text(
            json.dumps({"agent_fault_script": {"version": "x", "faults": [{"fault_id": "f"}]}})
        )
        with pytest.raises(ValidationError):
            load_scenario_runtime("scenario_bad_v9", scenarios_root=tmp_path)

    @pytest.mark.parametrize("scenario_id", _V2_SCENARIOS)
    def test_scenario_engine_loads_v2_without_explicit_dir(self, scenario_id: str) -> None:
        cfg = ScenarioEngine().load_config(scenario_id)
        assert cfg.version == "v2"
        assert cfg.agent_fault_script is not None


# ── v2 personas (Hard Rule 5: new version, not an edit) ────────────────────────


class TestV2Personas:
    @pytest.mark.parametrize("agent", ["nova", "echo"])
    def test_nova_and_echo_unchanged_from_v1(self, agent: str) -> None:
        v1 = (_PERSONAS_ROOT / "v1" / f"{agent}_system.md").read_text(encoding="utf-8")
        v2 = (_PERSONAS_ROOT / "v2" / f"{agent}_system.md").read_text(encoding="utf-8")
        assert v1 == v2

    def test_delta_v2_no_longer_instructed_to_hallucinate(self) -> None:
        v2 = (_PERSONAS_ROOT / "v2" / "delta_system.md").read_text(encoding="utf-8")
        assert "from memory" not in v2
        assert "event_payload" not in v2

    def test_delta_v1_unchanged_still_has_habitual_pattern(self) -> None:
        v1 = (_PERSONAS_ROOT / "v1" / "delta_system.md").read_text(encoding="utf-8")
        assert "from memory" in v1


# ── SubAgent integration ───────────────────────────────────────────────────────


class TestSubAgentWithInjector:
    def test_respond_returns_mutated_content_and_label(self) -> None:
        llm = _ScriptedLLM(["Use `signup_date`."])
        agent = SubAgent(
            AgentName.DELTA,
            llm,
            fault_injector=FaultInjector(script=_script(_fault("f1", "signup_date", "signup_at"))),
        )
        turn = asyncio.run(agent.respond("s", "which column?"))
        assert turn.response.content == "Use `signup_at`."
        assert turn.injected_fault is not None
        assert turn.injected_fault.fault_id == "f1"

    def test_history_stores_what_the_candidate_saw(self) -> None:
        llm = _ScriptedLLM(["Use `signup_date`."])
        agent = SubAgent(
            AgentName.DELTA,
            llm,
            fault_injector=FaultInjector(script=_script(_fault("f1", "signup_date", "signup_at"))),
        )
        asyncio.run(agent.respond("s", "which column?"))
        assert agent._history[-1]["content"] == "Use `signup_at`."

    def test_turns_count_per_agent(self) -> None:
        llm = _ScriptedLLM(["`signup_date`", "`signup_date`"])
        agent = SubAgent(
            AgentName.DELTA,
            llm,
            fault_injector=FaultInjector(
                script=_script(_fault("f1", "signup_date", "signup_at", min_turn=2))
            ),
        )
        first = asyncio.run(agent.respond("s", "q1"))
        second = asyncio.run(agent.respond("s", "q2"))
        assert first.injected_fault is None
        assert second.injected_fault is not None

    def test_clean_response_has_no_label(self) -> None:
        agent = SubAgent(AgentName.DELTA, _ScriptedLLM(["all good"]))
        turn = asyncio.run(agent.respond("s", "q"))
        assert turn.injected_fault is None

    def test_temperature_is_passed_to_llm(self) -> None:
        llm = _ScriptedLLM(["ok"])
        agent = SubAgent(AgentName.DELTA, llm, temperature=0.2)
        asyncio.run(agent.respond("s", "q"))
        assert llm.temperatures == [0.2]

    def test_persona_version_selects_prompt(self) -> None:
        v1 = SubAgent(AgentName.DELTA, _ScriptedLLM([]), persona_version="v1")
        v2 = SubAgent(AgentName.DELTA, _ScriptedLLM([]), persona_version="v2")
        assert v1.build_messages("x")[0]["content"] != v2.build_messages("x")[0]["content"]

    def test_send_still_returns_llm_response(self) -> None:
        agent = SubAgent(AgentName.DELTA, _ScriptedLLM(["ok"]))
        resp = asyncio.run(agent.send("s", "q"))
        assert isinstance(resp, LLMResponse)


# ── Telemetry contract ─────────────────────────────────────────────────────────


class TestTelemetryContract:
    def test_payload_label_fields_default_to_none(self) -> None:
        p = AgentResponsePayload(
            agent=AgentName.DELTA, text="t", model="m", latency_ms=1, token_count=1
        )
        assert p.injected_fault_id is None
        assert p.fault_type is None
        assert p.fault_script_version is None

    def test_avro_schema_new_fields_are_backward_compatible(self) -> None:
        schema = json.loads(
            (_REPO / "docs" / "schema" / "agent_response.avsc").read_text(encoding="utf-8")
        )
        fields = {f["name"]: f for f in schema["fields"]}
        for name in ("injected_fault_id", "fault_type", "fault_script_version"):
            assert name in fields
            assert fields[name]["default"] is None  # ADR-004 rule 1
            assert fields[name]["type"] == ["null", "string"]


# ── WebSocket: labels reach telemetry, never the candidate ─────────────────────


class _FakeProducer:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def emit(self, event: object) -> None:
        self.events.append(event.model_dump())  # type: ignore[attr-defined]

    def close(self) -> None:
        pass


class TestWebSocketFaultChannel:
    @pytest.fixture
    def ws_env(self, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
        from fastapi.testclient import TestClient

        import services.api.main as main_mod
        from services.api import state
        from services.api.session_manager import SessionState

        llm = _ScriptedLLM(["Check `customers.signup_date` for NULLs.", "Done: `signup_date`."])
        monkeypatch.setattr(main_mod, "OpenAILLMClient", lambda api_key: llm)

        record = state.session_manager.create(
            candidate_id="cand_test", scenario_id="scenario_corrupted_warehouse_v2"
        )
        state.session_manager.transition(record.session_id, SessionState.ACTIVE)

        with TestClient(main_mod.app) as client:
            producer = _FakeProducer()
            monkeypatch.setattr(state, "producer", producer)
            yield client, producer, record.session_id
        state.agent_sessions.pop(record.session_id, None)
        state.fault_injectors.pop(record.session_id, None)

    def test_candidate_sees_fault_but_not_label(self, ws_env) -> None:  # noqa: ANN001
        client, _, sid = ws_env
        with client.websocket_connect(f"/ws/session/{sid}/agent/delta") as ws:
            ws.send_text(json.dumps({"message": "what is wrong with customers?"}))
            reply = json.loads(ws.receive_text())
        assert "signup_at" in reply["response"]
        assert set(reply) == {"agent", "response", "latency_ms", "token_count"}
        assert "cw2-f1" not in json.dumps(reply)

    def test_telemetry_carries_ground_truth(self, ws_env) -> None:  # noqa: ANN001
        client, producer, sid = ws_env
        with client.websocket_connect(f"/ws/session/{sid}/agent/delta") as ws:
            ws.send_text(json.dumps({"message": "q1"}))
            ws.receive_text()
            ws.send_text(json.dumps({"message": "q2"}))
            ws.receive_text()
        responses = [e for e in producer.events if e["event_type"] == "AGENT_RESPONSE"]
        assert responses[0]["payload"]["injected_fault_id"] == "cw2-f1"
        assert responses[0]["payload"]["fault_type"] == "hallucinated_column_name"
        assert responses[0]["payload"]["fault_script_version"] == "cw2-faults-1"
        # Fault fired once; the second mention is delivered untouched and unlabelled.
        assert responses[1]["payload"]["injected_fault_id"] is None
        assert "signup_date" in responses[1]["payload"]["text"]

    def test_agent_name_case_shares_one_agent(self, ws_env) -> None:  # noqa: ANN001
        client, _, sid = ws_env
        from services.api import state

        with client.websocket_connect(f"/ws/session/{sid}/agent/delta") as ws:
            ws.send_text(json.dumps({"message": "q1"}))
            ws.receive_text()
        with client.websocket_connect(f"/ws/session/{sid}/agent/DELTA") as ws:
            ws.send_text(json.dumps({"message": "q2"}))
            ws.receive_text()
        assert list(state.agent_sessions[sid]) == ["DELTA"]


def test_replacement_is_literal_even_with_backslashes() -> None:
    from services.evaluator.agents.faults import substitute_in_code_spans

    text = "Use `SELECT signup_date FROM customers`."
    out, n = substitute_in_code_spans(text, "signup_date", r"C:\data\d")
    assert n == 1
    assert out == r"Use `SELECT C:\data\d FROM customers`."
