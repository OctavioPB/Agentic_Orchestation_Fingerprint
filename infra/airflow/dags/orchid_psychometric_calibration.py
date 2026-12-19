"""Airflow DAG: orchid_psychometric_calibration

Weekly psychometric calibration (Sprint 16, ADR-012). For every tenant with fingerprints,
fits the many-facet Rasch scale (candidate × scenario × dimension × rater) and one latent
profile model per scenario version, and stores the report in
``psychometric_calibrations``. Never changes a score. Thin wrapper; logic in
services/airflow_tasks.py::psychometric_calibration → services/evaluator/psychometrics.py.
"""

from _orchid import run_orchid
from airflow.decorators import dag, task
from airflow.utils.dates import days_ago


@dag(
    dag_id="orchid_psychometric_calibration",
    schedule="@weekly",
    start_date=days_ago(7),
    catchup=False,
    max_active_runs=1,
    tags=["orchid", "psychometrics", "calibration"],
)
def orchid_psychometric_calibration() -> None:
    """Fits and stores one psychometric calibration per tenant."""

    @task
    def calibrate() -> dict:
        return run_orchid("psychometric_calibration", {})

    calibrate()


orchid_psychometric_calibration()
