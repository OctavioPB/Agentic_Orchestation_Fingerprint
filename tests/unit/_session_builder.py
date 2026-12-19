"""Readable builder for synthetic telemetry sessions used by scoring tests.

Times are seconds from session start. Not a test module (leading underscore).
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

_T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _ts(sec: float) -> str:
    return (_T0 + timedelta(seconds=sec)).isoformat()


class SessionBuilder:
    def __init__(self) -> None:
        self.events: list[dict] = [
            {
                "event_id": "start",
                "event_type": "SCENARIO_STARTED",
                "timestamp": _ts(0),
                "payload": {},
            }
        ]
        self._n = 0

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{self._n}"

    def response(
        self,
        at: float,
        *,
        agent: str = "DELTA",
        fault_id: str | None = None,
        text: str = "ok",
        script_version: str = "cw2-faults-1",
    ) -> str:
        rid = self._id("r")
        self.events.append(
            {
                "event_id": rid,
                "event_type": "AGENT_RESPONSE",
                "timestamp": _ts(at),
                "payload": {
                    "agent": agent,
                    "text": text,
                    "injected_fault_id": fault_id,
                    "fault_type": "hallucinated_column_name" if fault_id else None,
                    "fault_script_version": script_version if fault_id else None,
                },
            }
        )
        return rid

    def correct(
        self, target: str, at: float, *, error_type: str | None = "hallucinated_column_name"
    ) -> str:
        cid = self._id("c")
        self.events.append(
            {
                "event_id": cid,
                "event_type": "CORRECTION_ISSUED",
                "timestamp": _ts(at),
                "payload": {"original_event_id": target, "error_type": error_type},
            }
        )
        return cid

    # ── Sprint 14: process and outcome evidence ─────────────────────────────

    def prompt(self, at: float, text: str = "What is failing?", *, agent: str = "DELTA") -> str:
        pid = self._id("p")
        self.events.append(
            {
                "event_id": pid,
                "event_type": "PROMPT_SENT",
                "timestamp": _ts(at),
                "payload": {"agent": agent, "text": text, "context": {}},
            }
        )
        return pid

    def command(self, at: float, command: str, *, exit_code: int = 0) -> str:
        xid = self._id("x")
        self.events.append(
            {
                "event_id": xid,
                "event_type": "CODE_EXECUTED",
                "timestamp": _ts(at),
                "payload": {"command": command, "exit_code": exit_code},
            }
        )
        return xid

    def chaos(self, at: float, chaos_type: str = "KILL_CONSUMER") -> SessionBuilder:
        self.events.append(
            {
                "event_id": self._id("k"),
                "event_type": "CHAOS_INJECTED",
                "timestamp": _ts(at),
                "payload": {"chaos_type": chaos_type, "injected_at": _ts(at)},
            }
        )
        return self

    def outcome(
        self,
        at: float,
        check_id: str,
        passed: bool,
        *,
        version: str = "test-outcome-1",
        chaos_related: bool = False,
    ) -> SessionBuilder:
        self.events.append(
            {
                "event_id": self._id("o"),
                "event_type": "OUTCOME_CHECKED",
                "timestamp": _ts(at),
                "payload": {
                    "check_id": check_id,
                    "checks_version": version,
                    "passed": passed,
                    "chaos_related": chaos_related,
                },
            }
        )
        return self

    def end(self, at: float) -> SessionBuilder:
        self.events.append(
            {"event_id": "end", "event_type": "SCENARIO_ENDED", "timestamp": _ts(at), "payload": {}}
        )
        return self

    def copy(self) -> SessionBuilder:
        clone = SessionBuilder()
        clone.events = copy.deepcopy(self.events)
        clone._n = self._n
        return clone
