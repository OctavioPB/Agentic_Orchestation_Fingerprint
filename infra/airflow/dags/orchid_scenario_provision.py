"""Airflow DAG: orchid_scenario_provision

Thin wrapper; logic in services/airflow_tasks.py::provision_session (orchid venv).

Trigger parameters:
    scenario_id  (str)  — e.g. "scenario_corrupted_warehouse_v1"
    template_id  (str)  — instead of scenario_id: the API assigns one of the template's
                          forms (ADR-022)
    field_test   (bool) — with template_id: also use forms not yet shown parallel
    candidate_id (str)  — unique candidate identifier
    tenant_id    (str)  — defaults to "default"
    container_id (str)  — the candidate's sandbox container; binds the session to it so
                          terminal commands are recorded (CODE_EXECUTED). Without it the
                          session starts but no commands are recorded.

The run id is passed as the Idempotency-Key source (ADR-023): a retried task gets the
session its first try created.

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
        "container_id": "",
        "template_id": "",
        "field_test": False,
    },
)
def orchid_scenario_provision() -> None:
    """Provisions a new orchid assessment session."""

    @task()
    def provision_session(**context: object) -> dict:
        return run_orchid(
            "provision_session", {**context["params"], "run_id": context["run_id"]}
        )

    provision_session()


orchid_scenario_provision()
