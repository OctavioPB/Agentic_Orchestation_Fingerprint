"""Airflow DAG: orchid_chaos_inject

Waits until the configured trigger time, emits CHAOS_INJECTED to Kafka, then executes the
fault inside the sandbox container via Docker exec (Rule 3). Thin wrapper; logic in
services/airflow_tasks.py::chaos_inject → services/orchestrator/chaos_engine.py.

Trigger parameters:
    session_id    (str)  — active session identifier
    scenario_id   (str)  — used to load ChaosConfig from the scenario config
    container_id  (str)  — Docker container running the sandbox
    started_at    (str)  — ISO 8601 UTC session start; the wait is computed from it

Example trigger:
    airflow dags trigger orchid_chaos_inject \\
        --conf '{"session_id": "sess_abc123",
                 "scenario_id": "scenario_corrupted_warehouse_v2",
                 "container_id": "orchid-sandbox-sess_abc123",
                 "started_at": "2026-05-15T10:00:00+00:00"}'
"""

from _orchid import run_orchid
from airflow.decorators import dag, task
from airflow.utils.dates import days_ago


@dag(
    dag_id="orchid_chaos_inject",
    schedule=None,
    start_date=days_ago(1),
    catchup=False,
    tags=["orchid", "chaos"],
    params={"session_id": "", "scenario_id": "", "container_id": "", "started_at": ""},
)
def orchid_chaos_inject() -> None:
    """Injects a fault into a live assessment session at the configured time."""

    @task()
    def wait_and_inject(**context: object) -> dict:
        return run_orchid("chaos_inject", context["params"])

    wait_and_inject()


orchid_chaos_inject()
