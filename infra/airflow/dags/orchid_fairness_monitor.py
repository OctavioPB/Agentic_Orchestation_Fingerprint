"""Airflow DAG: orchid_fairness_monitor

Weekly fairness and drift monitor (Sprint 15, ADR-010). For every (tenant, scenario
version) with fingerprints, stores a fairness report in ``fairness_reports``; the latest
feeds the Compliance Pack. Never changes a score. Thin wrapper; logic in
services/airflow_tasks.py::fairness_monitor → services/evaluator/fairness.py.
"""

from _orchid import run_orchid
from airflow.decorators import dag, task
from airflow.utils.dates import days_ago


@dag(
    dag_id="orchid_fairness_monitor",
    schedule="@weekly",
    start_date=days_ago(7),
    catchup=False,
    max_active_runs=1,
    tags=["orchid", "compliance", "fairness"],
)
def orchid_fairness_monitor() -> None:
    """Computes and stores one fairness report per tenant and scenario version."""

    @task
    def compute_reports() -> dict:
        return run_orchid("fairness_monitor", {})

    compute_reports()


orchid_fairness_monitor()
