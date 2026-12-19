"""Build the demo tenant's fingerprints with the real assembler (offline, no API cost).

    python -m data.synthetic.demo.build_demo_fingerprints

Writes ``data/synthetic/demo/demo_fingerprints.json``, which ``GET /auth/demo-token``
seeds into the ``demo`` tenant. Every candidate here is synthetic (CLAUDE.md Rule 1).

Each persona is a scripted v2 session (prompts, agent replies carrying the scenario's
scripted faults, corrections, terminal commands, the chaos fault, outcome checks). The
fingerprints come from ``assemble_fingerprint`` â€” the same scorers, evidence catalogue,
report grounding and strategy map as production â€” with a deterministic stand-in for the
LLM (``services.evaluator.scripted.ScriptedJudge``): a Shadow Agent that rates prompts from
the persona's prompt quality, and a report writer that cites the evidence it is given. No
network, no API key.

Re-run after changing scoring so the demo shows what the current version produces.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from services.evaluator.scripted import (
    DEFAULT_T0,
    JudgeProfile,
    ScriptedSession,
    assemble_offline,
)

OUT = Path(__file__).with_name("demo_fingerprints.json")
T0 = DEFAULT_T0
CW, SP = "scenario_corrupted_warehouse_v2", "scenario_silent_pipeline_v2"
Session = ScriptedSession


def demo_ids(i: int) -> tuple[str, str]:
    """(candidate_id, session_id) — the same ids the demo endpoint has always used."""
    return (
        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"demo-candidate-{i}")),
        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"demo-session-{i}")),
    )


@dataclass(frozen=True)
class Persona:
    name: str
    scenario_id: str
    prompt_quality: float  # 0â€“10 centre for the stand-in Shadow Agent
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


async def build() -> list[dict]:
    rows = []
    for i, make in enumerate(PERSONAS):
        persona, session = make()
        cid, sid = demo_ids(i)
        profile = JudgeProfile(
            name=persona.name,
            prompt_quality=persona.prompt_quality,
            style=persona.style,
            narrative=persona.narrative,
            trace=persona.trace,
        )
        fp = await assemble_offline(session, profile, session_id=sid, candidate_id=cid)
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
