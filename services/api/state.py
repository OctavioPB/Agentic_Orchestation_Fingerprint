"""Module-level singletons shared across FastAPI routes and WebSocket handlers.

Imported by both sessions.py and main.py to avoid circular imports.
All mutations happen inside async route handlers (single-threaded event loop).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from services.api.session_manager import SessionManager

if TYPE_CHECKING:
    from services.evaluator.agents.faults import FaultInjector
    from services.evaluator.agents.sub_agent import SubAgent
    from services.telemetry.producer import TelemetryProducer

session_manager: SessionManager = SessionManager()

# session_id → agent_name (str) → SubAgent instance (one per session × agent pair)
agent_sessions: dict[str, dict[str, SubAgent]] = {}

# session_id → FaultInjector shared by all of the session's agents (ADR-005).
# Absent for scenarios without a fault script (all v1 scenarios).
fault_injectors: dict[str, FaultInjector] = {}

# session_id → running asyncio timeout Task
timeout_tasks: dict[str, asyncio.Task[None]] = {}

# Kafka producer — initialized in lifespan, None if Kafka unavailable
producer: TelemetryProducer | None = None


def release_session(session_id: str, *, cancel_timeout: bool = True) -> None:
    """Drop a finished session's in-memory runtime (agents, fault injector, watchdog).

    Called when a session completes, times out or is purged; without it these maps grow
    with every session the process has ever served.
    """
    agent_sessions.pop(session_id, None)
    fault_injectors.pop(session_id, None)
    task = timeout_tasks.pop(session_id, None)
    if task is not None and cancel_timeout and not task.done():
        task.cancel()
