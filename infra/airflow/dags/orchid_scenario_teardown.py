"""Airflow DAG: orchid_scenario_teardown

Thin wrapper; logic in services/airflow_tasks.py. Two tasks, in order:
  1. teardown_session   — complete the session via the API (SCENARIO_ENDED), unbind it
     from the sandbox and optionally archive its log.
  2. run_outcome_checks — when the scenario declares outcome checks (v2+) and a
     container_id is given, run them inside the still-running sandbox and emit one
     OUTCOME_CHECKED event each (ADR-009). Skipped otherwise. Runs even if teardown
     failed (trigger_rule="all_done").

The order matches AI-solo runs (session ended, then checks), so candidate and AI-solo
durations stop at the same point; and a failing check can never leave a session open.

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
    """Ends an orchid session and archives its log, then runs its outcome checks."""

    @task()
    def teardown_session(**context: object) -> dict:
        return run_orchid("teardown_session", context["params"])

    @task(trigger_rule="all_done")
    def run_outcome_checks(**context: object) -> dict:
        return run_orchid("run_outcome_checks", context["params"])

    teardown_session() >> run_outcome_checks()


orchid_scenario_teardown()
