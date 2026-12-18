"""Airflow DAG: orchid_scenario_teardown

Thin wrapper; logic in services/airflow_tasks.py. Two tasks, in order:
  1. run_outcome_checks — when the scenario declares outcome checks (v2+) and a
     container_id is given, run them inside the still-running sandbox and emit one
     OUTCOME_CHECKED event each (ADR-009). Skipped otherwise.
  2. teardown_session   — complete the session via the API and optionally archive its log.

Trigger parameters:
    session_id    (str)  — session to tear down
    scenario_id   (str)  — optional; needed to load the outcome checks
    container_id  (str)  — optional; sandbox container to run the checks in
    archive_dir   (str)  — optional directory to archive the session JSON log
"""

from _orchid import run_orchid
from airflow.decorators import dag, task
from airflow.utils.dates import days_ago


@dag(
    dag_id="orchid_scenario_teardown",
    schedule=None,
    start_date=days_ago(1),
    catchup=False,
    tags=["orchid", "scenario", "teardown"],
    params={"session_id": "", "scenario_id": "", "container_id": "", "archive_dir": ""},
)
def orchid_scenario_teardown() -> None:
    """Runs outcome checks, then tears down an orchid session and archives its log."""

    @task()
    def run_outcome_checks(**context: object) -> dict:
        return run_orchid("run_outcome_checks", context["params"])

    @task()
    def teardown_session(**context: object) -> dict:
        return run_orchid("teardown_session", context["params"])

    run_outcome_checks() >> teardown_session()


orchid_scenario_teardown()
