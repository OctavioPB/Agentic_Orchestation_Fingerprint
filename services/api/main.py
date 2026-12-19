"""orchid API — FastAPI application entry point.

Exposes:
  REST  : /sessions  (see sessions.py router)
  WS    : /ws/session/{session_id}/agent/{agent_name}
"""
from __future__ import annotations

import json
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from services.api import state
from services.api.admin import router as admin_router
from services.api.calibration import router as calibration_router
from services.api.candidates import router as candidates_router
from services.api.compliance import router as compliance_router
from services.api.demo import router as demo_router
from services.api.interview import router as interview_router
from services.api.psychometrics import router as psychometrics_router
from services.api.scenarios import router as scenarios_router
from services.api.session_manager import SessionState
from services.api.sessions import router as sessions_router
from services.api.validity import router as validity_router
from services.api.webhooks import router as webhooks_router
from services.evaluator.agents.cassette import FileCassetteStore, RecordingLLMClient
from services.evaluator.agents.faults import FaultInjector, load_scenario_runtime
from services.evaluator.agents.llm_client import LLMClient, OpenAILLMClient
from services.evaluator.agents.sub_agent import SubAgent
from services.telemetry.models import (
    AgentName,
    AgentResponsePayload,
    PromptSentPayload,
    TelemetryEvent,
)

logger = structlog.get_logger(__name__)

_OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
_KAFKA_BOOTSTRAP = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:29092")
_RECORD_CASSETTES = os.getenv("ORCHID_RECORD_CASSETTES", "1") != "0"


# ── Lifespan ───────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    # OpenTelemetry GenAI spans/metrics: exported only when OTEL_EXPORTER_OTLP_ENDPOINT is
    # set (ADR-017); otherwise instrumentation is a no-op.
    from services.evaluator.agents.genai_telemetry import configure_from_env

    configure_from_env("orchid-api")
    # Initialize Kafka producer (best-effort — API works without Kafka)
    try:
        from services.telemetry.producer import TelemetryProducer

        state.producer = TelemetryProducer(bootstrap_servers=_KAFKA_BOOTSTRAP)
        logger.info("kafka_producer_ready", bootstrap=_KAFKA_BOOTSTRAP)
    except Exception as exc:
        logger.warning("kafka_producer_unavailable", error=str(exc))
        state.producer = None

    # Initialize DB schema (best-effort)
    try:
        from services.api.database import init_db

        await init_db()
        logger.info("db_schema_initialized")
    except Exception as exc:
        logger.warning("db_init_failed", error=str(exc))

    yield

    # Shutdown: cancel all timeout tasks, close Kafka producer
    for task in list(state.timeout_tasks.values()):
        task.cancel()
    if state.producer:
        state.producer.close()
    logger.info("orchid_api_stopped")


# ── App ────────────────────────────────────────────────────────────────────────

app = FastAPI(title="orchid API", version="0.1.0", lifespan=lifespan)

_CORS_ORIGINS = os.getenv(
    "CORS_ORIGINS",
    "http://localhost:3000,http://127.0.0.1:3000",
).split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(demo_router)
app.include_router(sessions_router)
app.include_router(candidates_router)
app.include_router(webhooks_router)
app.include_router(scenarios_router)
app.include_router(admin_router)
app.include_router(calibration_router)
app.include_router(compliance_router)
app.include_router(interview_router)
app.include_router(psychometrics_router)
app.include_router(validity_router)


# ── WebSocket endpoint ─────────────────────────────────────────────────────────


@app.websocket("/ws/session/{session_id}/agent/{agent_name}")
async def agent_websocket(
    websocket: WebSocket,
    session_id: str,
    agent_name: str,
) -> None:
    """Real-time WebSocket channel between the sandbox and a sub-agent.

    Protocol (JSON):
      client → server : {"message": "<candidate instruction>"}
      server → client : {"agent": "DELTA", "response": "...", "latency_ms": N, "token_count": N}
      server → client : {"error": "<description>"}  on non-fatal errors
    """
    # Validate session
    record = state.session_manager.get(session_id)
    if record is None:
        await websocket.close(code=4404, reason="session not found")
        return
    if record.state != SessionState.ACTIVE:
        await websocket.close(
            code=4409, reason=f"session not active (state={record.state})"
        )
        return

    # Validate agent name
    try:
        agent_enum = AgentName(agent_name.upper())
    except ValueError:
        await websocket.close(code=4400, reason=f"unknown agent: {agent_name!r}")
        return

    await websocket.accept()
    logger.info("ws_connected", session_id=session_id, agent=agent_name)

    # Get or create SubAgent instance for this session × agent pair. Keyed by the
    # canonical agent name so /agent/delta and /agent/DELTA share one history and one
    # turn counter (fault triggers depend on the turn count).
    agent_key = agent_enum.value
    if session_id not in state.agent_sessions:
        state.agent_sessions[session_id] = {}
    if agent_key not in state.agent_sessions[session_id]:
        runtime = load_scenario_runtime(record.scenario_id)
        # One injector per session, shared by all agents: each fault fires once per session.
        if session_id not in state.fault_injectors and runtime.fault_script is not None:
            state.fault_injectors[session_id] = FaultInjector(script=runtime.fault_script)
        client: LLMClient = OpenAILLMClient(api_key=_OPENAI_API_KEY)
        if _RECORD_CASSETTES:
            # Record/replay (Sprint 15, ADR-010): every sub-agent call goes to the
            # session's cassette so audits can reproduce what the candidate saw.
            client = RecordingLLMClient(
                client, FileCassetteStore(), session_id=session_id, channel=agent_key
            )
        state.agent_sessions[session_id][agent_key] = SubAgent(
            name=agent_enum,
            client=client,
            persona_version=runtime.persona_version,
            temperature=runtime.sub_agent_temperature,
            fault_injector=state.fault_injectors.get(session_id),
        )
    sub_agent = state.agent_sessions[session_id][agent_key]

    try:
        while True:
            raw = await websocket.receive_text()

            # Parse incoming message
            try:
                data = json.loads(raw)
                user_message: str = data.get("message", "")
            except json.JSONDecodeError:
                await websocket.send_text(
                    json.dumps({"error": "invalid JSON — expected {\"message\": \"...\"}"}),
                )
                continue

            if not user_message.strip():
                continue

            # Emit PROMPT_SENT to Kafka (best-effort)
            if state.producer:
                try:
                    prompt_event = TelemetryEvent.prompt_sent(
                        session_id,
                        PromptSentPayload(agent=agent_enum, text=user_message),
                    )
                    await state.producer.emit(prompt_event)
                except Exception as exc:
                    logger.warning("kafka_emit_failed", event="PROMPT_SENT", error=str(exc))

            # Call sub-agent
            try:
                turn = await sub_agent.respond(
                    session_id=session_id, user_message=user_message
                )
                response = turn.response
                fault = turn.injected_fault
            except Exception as exc:
                logger.error("sub_agent_error", session_id=session_id, error=str(exc))
                await websocket.send_text(
                    json.dumps({"error": f"agent error: {exc}"}),
                )
                continue

            # Emit AGENT_RESPONSE to Kafka (best-effort)
            if state.producer:
                try:
                    resp_event = TelemetryEvent.agent_response(
                        session_id,
                        AgentResponsePayload(
                            agent=agent_enum,
                            text=response.content,
                            model=response.model,
                            latency_ms=response.latency_ms,
                            token_count=response.total_tokens,
                            injected_fault_id=fault.fault_id if fault else None,
                            fault_type=fault.fault_type if fault else None,
                            fault_script_version=(
                                fault.fault_script_version if fault else None
                            ),
                        ),
                    )
                    await state.producer.emit(resp_event)
                except Exception as exc:
                    logger.warning(
                        "kafka_emit_failed", event="AGENT_RESPONSE", error=str(exc)
                    )

            # Send response to client
            await websocket.send_text(
                json.dumps(
                    {
                        "agent": agent_enum.value,
                        "response": response.content,
                        "latency_ms": response.latency_ms,
                        "token_count": response.total_tokens,
                    }
                )
            )

    except WebSocketDisconnect:
        logger.info("ws_disconnected", session_id=session_id, agent=agent_name)
