"""Airflow DAG: orchid_ai_solo_baseline

One DAG run = one AI-solo baseline run of a scenario version (ADR-009 §8). Thin wrapper;
logic in services/airflow_tasks.py::ai_solo_run → services/orchestrator/ai_solo.py. Chaos
is injected by ChaosEngine inside this task, concurrently with the AI agent, so Rule 3
holds (DAG-triggered, CHAOS_INJECTED emitted before the fault lands).

Steps: start a fresh sandbox container → run the AI alone (with chaos and background
traffic) → outcome checks → archive the events and append the run to
data/scenarios/agents/baseline/<scenario_id>_ai_solo_runs.json → remove the container.

Trigger parameters:
    scenario_id  (str)  — required; must declare outcome_checks (v2+)
    model        (str)  — optional; defaults to the sub-agent model
    network      (str)  — optional docker network for the sandbox; defaults to
                          ORCHID_SANDBOX_NETWORK
    record       (bool) — append to the distribution (default true)
    traffic_interval_sec (float) — synthetic PROMPT_SENT traffic period (default 10 s); the
                          sandbox pipeline needs traffic to pass events_persisted

Twenty runs (the minimum to score efficiency) — up to 4 run concurrently:
    for i in $(seq 1 20); do
      airflow dags trigger orchid_ai_solo_baseline \\
          --conf '{"scenario_id": "scenario_corrupted_warehouse_v2"}'
    done

Requires OPENAI_API_KEY (each run makes up to ~80 model calls).
"""

from _orchid import run_orchid
from airflow.decorators import dag, task
from airflow.utils.dates import days_ago


@dag(
    dag_id="orchid_ai_solo_baseline",
    schedule=None,
    start_date=days_ago(1),
    catchup=False,
    max_active_runs=4,
    tags=["orchid", "baseline", "ai-solo"],
    params={
        "scenario_id": "",
        "model": "",
        "network": "",
        "record": True,
        "traffic_interval_sec": 10,
    },
)
def orchid_ai_solo_baseline() -> None:
    """Runs one AI-solo session of a scenario version and records it as a baseline run."""

    @task(execution_timeout=None)
    def run_ai_solo(**context: object) -> dict:
        return run_orchid("ai_solo_run", context["params"])

    run_ai_solo()


orchid_ai_solo_baseline()
