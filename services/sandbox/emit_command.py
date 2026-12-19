"""Emit one CODE_EXECUTED telemetry event for a command the candidate ran (Sprint 14).

Invoked in the background by ``orchid_command_hook.sh`` after every interactive shell
command. Records the command line and its exit status only — never stdout, never file
contents. A no-op when no session is bound (ORCHID_SESSION_ID or the session file
written at provisioning) or Kafka is unreachable, so telemetry
problems can never break the candidate's terminal.

Usage: emit_command.py <exit_code> <command...>
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import UTC, datetime

TOPIC = "orchid.sandbox.code_executed"
MAX_COMMAND_CHARS = 2000


def build_event(session_id: str, command: str, exit_code: int) -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "session_id": session_id,
        "timestamp": datetime.now(UTC).isoformat(),
        "event_type": "CODE_EXECUTED",
        "payload": {
            "command": command[:MAX_COMMAND_CHARS],
            "exit_code": exit_code,
            "stdout": "",
            "stderr": "",
        },
    }


SESSION_FILE = os.environ.get("ORCHID_SESSION_FILE", "/run/orchid/session_id")


def current_session_id() -> str:
    """ORCHID_SESSION_ID, else the session the orchestrator bound to this sandbox."""
    sid = os.environ.get("ORCHID_SESSION_ID", "").strip()
    if sid:
        return sid
    try:
        with open(SESSION_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def main(argv: list[str]) -> int:
    session_id = current_session_id()
    if not session_id or len(argv) < 2:
        return 0
    try:
        exit_code = int(argv[0])
    except ValueError:
        return 0
    command = " ".join(argv[1:]).strip()
    if not command:
        return 0
    event = build_event(session_id, command, exit_code)
    try:
        from kafka import KafkaProducer  # noqa: PLC0415 — only inside the sandbox image

        producer = KafkaProducer(
            bootstrap_servers=os.environ.get("KAFKA_BROKERS", "kafka:9092"),
            value_serializer=lambda v: json.dumps(v).encode(),
            key_serializer=lambda k: k.encode(),
        )
        producer.send(TOPIC, key=session_id, value=event)
        producer.flush(timeout=3)
        producer.close(timeout=3)
    except Exception:  # noqa: BLE001 — telemetry must never disturb the candidate
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
