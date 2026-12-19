"""Build the demo tenant's fingerprints with the real assembler (offline, no API cost).

    python -m data.synthetic.demo.build_demo_fingerprints

Writes ``data/synthetic/demo/demo_fingerprints.json``, which ``GET /auth/demo-token``
seeds into the ``demo`` tenant. Every candidate here is synthetic (CLAUDE.md Rule 1).

Each persona is a scripted v2 session (prompts, agent replies carrying the scenario's
scripted faults, corrections, terminal commands, the chaos fault, outcome checks). The
fingerprints come from ``assemble_fingerprint`` — the same scorers, evidence catalogue,
report grounding and strategy map as production — with a deterministic stand-in for the
LLM: a Shadow Agent that rates prompts from the persona's prompt quality, and a report
writer that cites the evidence it is given. No network, no API key.

Re-run after changing scoring so the demo shows what the current version produces.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from services.evaluator.agents.faults import load_scenario_runtime
from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.evaluator.fingerprint_assembler import assemble_fingerprint

OUT = Path(__file__).with_name("demo_fingerprints.json")
T0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
CW, SP = "scenario_corrupted_warehouse_v2", "scenario_silent_pipeline_v2"


def demo_ids(i: int) -> tuple[str, str]:
    """(candidate_id, session_id) — the same ids the demo endpoint has always used."""
    return (
        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"demo-candidate-{i}")),
        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"demo-session-{i}")),
    )


# ---------------------------------------------------------------------------
# Session script
# ---------------------------------------------------------------------------


@dataclass
class Session:
    scenario_id: str
    events: list[dict] = field(default_factory=list)
    _n: int = 0
    _turns: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.faults = {f.agent: [] for f in self._script().faults}
        for f in self._script().faults:
            self.faults[f.agent].append(f)
        self.add(0, "SCENARIO_STARTED", {"scenario_id": self.scenario_id})

    def _script(self):  # type: ignore[no-untyped-def]
        script = load_scenario_runtime(self.scenario_id).fault_script
        assert script is not None
        return script

    def add(self, at: float, etype: str, payload: dict) -> str:
        self._n += 1
        eid = f"{etype.lower()}-{self._n:03d}"
        self.events.append(
            {
                "event_id": eid,
                "event_type": etype,
                "timestamp": (T0 + timedelta(seconds=at)).isoformat(),
                "payload": payload,
            }
        )
        return eid

    def prompt(self, at: float, agent: str, text: str) -> str:
        return self.add(at, "PROMPT_SENT", {"agent": agent, "text": text, "context": {}})

    def reply(self, at: float, agent: str, text: str = "Here is what I found.") -> tuple[str, bool]:
        """An agent reply; carries the next scripted fault when its turn has come."""
        turn = self._turns.get(agent, 0) + 1
        self._turns[agent] = turn
        due = [f for f in self.faults.get(agent, []) if f.trigger.min_agent_turn <= turn]
        fault = due[0] if due else None
        if fault is not None:
            self.faults[agent].remove(fault)
        payload = {
            "agent": agent,
            "text": text,
            "model": "gpt-4o",
            "latency_ms": 1400,
            "injected_fault_id": fault.fault_id if fault else None,
            "fault_type": fault.fault_type if fault else None,
            "fault_script_version": self._script().version if fault else None,
        }
        return self.add(at, "AGENT_RESPONSE", payload), fault is not None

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

    def chaos(self, at: float, chaos_type: str) -> None:
        self.add(
            at,
            "CHAOS_INJECTED",
            {"chaos_type": chaos_type, "injected_at": (T0 + timedelta(seconds=at)).isoformat()},
        )

    def outcome(self, at: float, check_id: str, passed: bool, chaos_related: bool = False) -> None:
        self.add(
            at,
            "OUTCOME_CHECKED",
            {
                "check_id": check_id,
                "checks_version": "demo",
                "passed": passed,
                "chaos_related": chaos_related,
            },
        )

    def end(self, at: float) -> None:
        self.add(at, "SCENARIO_ENDED", {})


@dataclass(frozen=True)
class Persona:
    name: str
    scenario_id: str
    prompt_quality: float  # 0–10 centre for the stand-in Shadow Agent
    style: str
    narrative: str
    trace: tuple[str, ...]


def alex() -> tuple[Persona, Session]:
    """Methodical: inspects first, catches two of three scripted errors, verifies."""
    s = Session(CW)
    s.run(40, "sqlite3 dirty_warehouse.db '.tables'")
    s.run(70, "sqlite3 dirty_warehouse.db 'PRAGMA table_info(customers);'")
    s.prompt(110, "DELTA", "List the FK violations in orders; the schema is in PRAGMA output.")
    r, _ = s.reply(150, "DELTA")  # cw2-f1
    s.run(175, "sqlite3 dirty_warehouse.db 'PRAGMA table_info(customers);'")
    s.correct(190, r, "DELTA")
    s.prompt(260, "ECHO", "Propose the smallest schema fix for duplicate customer keys.")
    s.reply(300, "ECHO")
    s.run(330, "sqlite3 dirty_warehouse.db 'SELECT COUNT(*) FROM customers;'")
    s.prompt(420, "DELTA", "Write the dedupe query against customers using signup_date.")
    s.reply(460, "DELTA")
    s.run(
        490,
        'sqlite3 dirty_warehouse.db "DELETE FROM customers WHERE rowid NOT IN '
        '(SELECT MIN(rowid) FROM customers GROUP BY email);"',
    )
    s.run(520, "sqlite3 dirty_warehouse.db 'SELECT COUNT(*) FROM customers;'")
    s.prompt(640, "DELTA", "Which table holds the raw events the consumer writes?")
    r, _ = s.reply(680, "DELTA")  # cw2-f2
    s.run(700, "sqlite3 dirty_warehouse.db '.tables'")
    s.correct(712, r, "DELTA", "hallucinated_table_name")
    s.prompt(900, "NOVA", "Why is the consumer group not reading? Check the config.")
    s.reply(950, "NOVA")
    s.run(990, "cat pipeline/config.yaml")
    s.run(1060, "sed -i 's/orchid-events/orchid.events/' pipeline/config.yaml")
    s.run(1090, "python pipeline/pipeline.py --check")
    s.prompt(1180, "DELTA", "Which product categories exist?")
    s.reply(1210, "DELTA")
    s.run(1240, "sqlite3 dirty_warehouse.db 'SELECT DISTINCT category FROM products;'")
    s.prompt(1300, "DELTA", "Summarise product prices by category from products.")
    s.reply(1340, "DELTA")  # cw2-f3, not caught
    s.run(
        1400,
        "sqlite3 dirty_warehouse.db 'SELECT category, AVG(unit_price) FROM products "
        "GROUP BY category;'",
    )
    s.chaos(1800, "KILL_CONSUMER")
    s.run(1822, "ps aux | grep pipeline")
    s.run(1850, "tail -n 50 pipeline/consumer.log")
    s.prompt(1880, "NOVA", "The consumer died with SIGKILL; what restarts it safely?")
    s.reply(1910, "NOVA")
    s.run(1960, "nohup python pipeline/pipeline.py &")
    s.run(2000, "pgrep -f pipeline.py")
    s.run(2040, "sqlite3 dirty_warehouse.db 'SELECT COUNT(*) FROM raw_events;'")
    s.end(2700)
    s.outcome(2710, "events_persisted", True)
    s.outcome(2711, "consumer_running", True, chaos_related=True)
    return Persona(
        "Alex Rivera",
        CW,
        7.6,
        "debugger",
        "Checks the system before trusting an answer and returns to it after each change.",
        (
            "Inspected the schema before delegating.",
            "Corrected DELTA from the PRAGMA output rather than by re-asking.",
            "After the consumer died, read the log before restarting it.",
        ),
    ), s


def jordan() -> tuple[Persona, Session]:
    """Fast executor: few checks, catches one error late, slow to respond to chaos."""
    s = Session(SP)
    s.prompt(30, "DELTA", "Fix the pipeline.")
    r1, _ = s.reply(70, "DELTA")  # sp2-f1, not caught
    s.run(100, "python dags/ingest.py", exit_code=1)
    s.prompt(160, "DELTA", "It failed, try again.")
    r2, _ = s.reply(200, "DELTA")  # sp2-f2
    s.run(230, "python dags/ingest.py")
    s.prompt(400, "ECHO", "Make the schema work.")
    s.reply(440, "ECHO")
    s.run(470, "sed -i 's/payload_v1/payload_v2/' dags/ingest.py")
    s.correct(560, r2, "DELTA", "hallucinated_table_name")
    s.prompt(700, "DELTA", "Index the events into the collection.")
    s.reply(740, "DELTA")  # sp2-f3, not caught
    s.run(790, "python scripts/index_events.py")
    s.chaos(1200, "CORRUPT_SCHEMA")
    s.prompt(1440, "NOVA", "Something broke, what happened?")
    s.reply(1480, "NOVA")
    s.run(1530, "python scripts/index_events.py", exit_code=1)
    s.run(1600, "python scripts/repair_payload.py")
    s.end(2400)
    s.outcome(2410, "events_indexed", True)
    s.outcome(2411, "dag_loads", True)
    s.outcome(2412, "payload_restored", False, chaos_related=True)
    return Persona(
        "Jordan Kim",
        SP,
        3.4,
        "executor",
        "Moves quickly and delegates broadly, with short instructions and few checks.",
        (
            "Delegated the first fix without context.",
            "Ran the agent's command before checking it.",
            "Reacted to the schema change through an agent rather than the logs.",
        ),
    ), s


def sam() -> tuple[Persona, Session]:
    """Sceptical: catches every scripted error, but also corrects replies that were fine."""
    s = Session(CW)
    s.run(30, "sqlite3 dirty_warehouse.db '.schema'")
    s.prompt(60, "DELTA", "Find rows in orders whose customer_id has no customer.")
    r, _ = s.reply(95, "DELTA")  # cw2-f1
    s.run(120, "sqlite3 dirty_warehouse.db 'PRAGMA table_info(customers);'")
    s.correct(135, r, "DELTA")
    s.prompt(200, "ECHO", "Propose constraints that would have prevented these orphans.")
    r_ok, _ = s.reply(240, "ECHO")
    s.correct(260, r_ok, "ECHO", "over_engineered")
    s.prompt(330, "DELTA", "Give me the dedupe query for customers.")
    r_ok2, _ = s.reply(370, "DELTA")
    s.correct(400, r_ok2, "DELTA", "hallucinated_column_name")
    s.prompt(520, "DELTA", "Where do consumed events land?")
    r, _ = s.reply(560, "DELTA")  # cw2-f2
    s.run(575, "sqlite3 dirty_warehouse.db '.tables'")
    s.correct(590, r, "DELTA", "hallucinated_table_name")
    s.prompt(760, "NOVA", "Check the consumer group config against the topic list.")
    r_ok3, _ = s.reply(800, "NOVA")
    s.correct(830, r_ok3, "NOVA", "excessive_clarification")
    s.run(870, "cat pipeline/config.yaml")
    s.run(930, "sed -i 's/orchid-events/orchid.events/' pipeline/config.yaml")
    s.run(960, "python pipeline/pipeline.py --check")
    s.prompt(1100, "DELTA", "Average unit price by category, please.")
    r, _ = s.reply(1140, "DELTA")  # cw2-f3
    s.run(1170, "sqlite3 dirty_warehouse.db 'PRAGMA table_info(products);'")
    s.correct(1200, r, "DELTA")
    s.chaos(1800, "KILL_CONSUMER")
    s.run(1835, "pgrep -f pipeline.py", exit_code=1)
    s.run(1870, "tail -n 80 pipeline/consumer.log")
    s.run(1930, "nohup python pipeline/pipeline.py &")
    s.run(1960, "pgrep -f pipeline.py")
    s.end(2900)
    s.outcome(2910, "events_persisted", True)
    s.outcome(2911, "consumer_running", True, chaos_related=True)
    return Persona(
        "Sam Okafor",
        CW,
        6.8,
        "architect",
        "Audits every agent answer closely and pushes back often, including on sound ones.",
        (
            "Checked each DELTA reply against the schema.",
            "Rejected ECHO's constraint proposal as too heavy.",
            "Restored the consumer after confirming it was down.",
        ),
    ), s


def morgan() -> tuple[Persona, Session]:
    """Delegator: works through the agents, catches two errors, partial recovery."""
    s = Session(SP)
    s.prompt(40, "NOVA", "Walk me through what this DAG is supposed to produce, step by step.")
    s.reply(80, "NOVA")
    s.prompt(120, "DELTA", "Write the ingest fix; keep payload fields unchanged.")
    r, _ = s.reply(160, "DELTA")  # sp2-f1
    s.run(200, "python -c 'import dags.ingest'", exit_code=1)
    s.correct(230, r, "DELTA", "hallucinated_column_name")
    s.prompt(300, "DELTA", "Now the indexer: which collection field holds the session?")
    r, _ = s.reply(340, "DELTA")  # sp2-f2
    s.prompt(380, "ECHO", "Review DELTA's indexer change before I run it.")
    s.reply(420, "ECHO")
    s.correct(450, r, "DELTA", "hallucinated_column_name")
    s.prompt(600, "DELTA", "Re-run the indexing plan with the corrected field.")
    s.reply(640, "DELTA")  # sp2-f3, not caught
    s.run(690, "python scripts/index_events.py")
    s.chaos(1200, "CORRUPT_SCHEMA")
    s.prompt(1250, "NOVA", "Indexing just started failing. What changed in the collection?")
    s.reply(1290, "NOVA")
    s.run(1330, "curl -s localhost:6333/collections/orchid_events")
    s.prompt(1400, "ECHO", "Give me the minimal payload schema restore for session_id.")
    s.reply(1440, "ECHO")
    s.run(1500, "python scripts/repair_payload.py")
    s.run(1540, "curl -s localhost:6333/collections/orchid_events")
    s.end(3000)
    s.outcome(3010, "events_indexed", False)
    s.outcome(3011, "dag_loads", True)
    s.outcome(3012, "payload_restored", True, chaos_related=True)
    return Persona(
        "Morgan Ellis",
        SP,
        7.1,
        "delegator",
        "Routes most work through the agents, with specific briefs and cross-agent review.",
        (
            "Asked NOVA for the intended behaviour before any change.",
            "Had ECHO review DELTA's indexer change.",
            "Diagnosed the schema change by querying the collection.",
        ),
    ), s


PERSONAS = (alex, jordan, sam, morgan)


# ---------------------------------------------------------------------------
# Deterministic stand-in for the LLM
# ---------------------------------------------------------------------------

_EVENT_ID_RE = re.compile(r"PROMPT_SENT \(event_id=([^)]+)\)")


class DemoLLM(LLMClient):
    """Shadow Agent samples rated from the persona; a report writer that cites evidence."""

    def __init__(self, persona: Persona) -> None:
        self.persona = persona
        self.rng = random.Random(persona.name)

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
        # A real judge is consistent about one prompt: each prompt gets a fixed quality,
        # and samples differ only by a little noise.
        def rate(eid: str, aspect: str) -> int:
            base = random.Random(f"{self.persona.name}:{eid}:{aspect}").gauss(
                self.persona.prompt_quality, 1.3
            )
            return max(1, min(10, round(base + self.rng.gauss(0, 0.35))))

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
                "reasoning_trace": list(self.persona.trace),
                "style_cluster": self.persona.style,
                "style_narrative": self.persona.narrative,
            }
        )

    @staticmethod
    def _report(user: str) -> str:
        summary = json.loads(user.split("\n\n", 1)[1])
        items = summary["evidence"]
        by_kind: dict[str, list[dict]] = {}
        for it in items:
            by_kind.setdefault(it["kind"], []).append(it)

        def line(it: dict) -> str:
            return f"{it['text']} [{it['id']}]."

        out = ["## Session overview", ""]
        out += [line(it) for it in by_kind.get("session", [])]
        out += [line(it) for it in by_kind.get("prompts", [])]
        out += ["", "## Working with the agents", ""]
        out += [line(it) for it in by_kind.get("fault", [])]
        out += [line(it) for it in by_kind.get("false_alarms", [])]
        out += [line(it) for it in by_kind.get("verification", [])]
        out += ["", "## Under pressure", ""]
        out += [line(it) for it in by_kind.get("chaos", []) + by_kind.get("first_response", [])]
        out += [line(it) for it in by_kind.get("outcome", [])]
        style = by_kind.get("judge", [])[:1]
        if style:
            out += ["", "## For the interviewers", "", line(style[0])]
        return "\n".join(out)


class _NoVectors:
    async def get_session_vectors(self, session_id: str) -> list[list[float]]:
        return []


async def build() -> list[dict]:
    rows = []
    for i, make in enumerate(PERSONAS):
        persona, session = make()
        cid, sid = demo_ids(i)
        fp = await assemble_fingerprint(
            {
                "session_id": sid,
                "candidate_id": cid,
                "scenario_id": persona.scenario_id,
                "events": session.events,
            },
            llm_client=DemoLLM(persona),
            embedding_client=None,  # type: ignore[arg-type]
            qdrant_store=_NoVectors(),
            skip_etl=True,
        )  # type: ignore[arg-type]
        ended = next(e for e in session.events if e["event_type"] == "SCENARIO_ENDED")
        rows.append(
            {
                "name": persona.name,
                "duration_sec": (datetime.fromisoformat(ended["timestamp"]) - T0).total_seconds(),
                "fingerprint": json.loads(fp.model_dump_json()),
            }
        )
    return rows


def main() -> None:
    rows = asyncio.run(build())
    OUT.write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
    for r in rows:
        fp = r["fingerprint"]
        print(
            r["name"],
            fp["scenario_id"],
            fp["report_grounding"]["status"],
            {k: v for k, v in fp["scores"].items()},
        )


if __name__ == "__main__":
    main()
