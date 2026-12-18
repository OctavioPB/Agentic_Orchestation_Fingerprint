"""Airflow DAG: orchid_scenario_provision

Thin wrapper; logic in services/airflow_tasks.py::provision_session (orchid venv).

Trigger parameters:
    scenario_id  (str)  — e.g. "scenario_corrupted_warehouse_v1"
    candidate_id (str)  — unique candidate identifier
    tenant_id    (str)  — defaults to "default"

Example CLI trigger:
    airflow dags trigger orchid_scenario_provision \\
        --conf '{"scenario_id":"scenario_corrupted_warehouse_v1","candidate_id":"cand_001"}'
"""

from _orchid import run_orchid
from airflow.decorators import dag, task
from airflow.utils.dates import days_ago


@dag(
    dag_id="orchid_scenario_provision",
    schedule=None,
    start_date=days_ago(1),
    catchup=False,
    tags=["orchid", "scenario", "provision"],
    params={
        "scenario_id": "scenario_corrupted_warehouse_v1",
        "candidate_id": "cand_unknown",
        "tenant_id": "default",
    },
)
def orchid_scenario_provision() -> None:
    """Provisions a new orchid assessment session."""

    @task()
    def provision_session(**context: object) -> dict:
        return run_orchid("provision_session", context["params"])

    provision_session()


orchid_scenario_provision()
