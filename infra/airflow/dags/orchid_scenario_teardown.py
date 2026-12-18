"""Airflow DAG: orchid_scenario_teardown

Thin wrapper — all orchestration logic lives in services/orchestrator/.

Two tasks, in order:
  1. run_outcome_checks — when the scenario declares outcome checks (v2+) and a
     container_id is given, run them inside the still-running sandbox and emit one
     OUTCOME_CHECKED event each (Sprint 14, ADR-009). Skipped otherwise.
  2. teardown_session   — complete the session via the API and optionally archive its log.

Trigger parameters:
    session_id    (str)  — session to tear down
    scenario_id   (str)  — optional; needed to load the outcome checks
    container_id  (str)  — optional; sandbox container to run the checks in
    archive_dir   (str)  — optional directory to archive the session JSON log

Example CLI trigger:
    airflow dags trigger orchid_scenario_teardown \\
        --conf '{"session_id":"sess_abc123",
                 "scenario_id":"scenario_corrupted_warehouse_v2",
                 "container_id":"orchid-sandbox-sess_abc123"}'
"""

import asyncio
import os
from pathlib import Path

from airflow.decorators import dag, task
from airflow.utils.dates import days_ago

_API_BASE_URL = os.getenv("ORCHID_API_BASE_URL", "http://api:8000")
_KAFKA_BROKERS = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")


@dag(
    dag_id="orchid_scenario_teardown",
    schedule=None,
    start_date=days_ago(1),
    catchup=False,
    tags=["orchid", "scenario", "teardown"],
    params={
        "session_id": "",
        "scenario_id": "",
        "container_id": "",
        "archive_dir": "",
    },
)
def orchid_scenario_teardown() -> None:
    """Runs outcome checks, then tears down an orchid session and archives its log."""

    @task()
    def run_outcome_checks(**context: object) -> dict:
        from services.orchestrator.outcome_verifier import OutcomeVerifier  # noqa: PLC0415
        from services.orchestrator.scenario_engine import ScenarioEngine  # noqa: PLC0415
        from services.telemetry.producer import TelemetryProducer  # noqa: PLC0415

        params = context["params"]
        session_id: str = params["session_id"]
        scenario_id: str = params.get("scenario_id", "")
        container_id: str = params.get("container_id", "")
        if not scenario_id or not container_id:
            return {"skipped": "scenario_id or container_id not provided"}

        config = ScenarioEngine(api_base_url=_API_BASE_URL).load_config(scenario_id)
        if config.outcome_checks is None:
            return {"skipped": f"{scenario_id} declares no outcome checks"}

        producer = TelemetryProducer(_KAFKA_BROKERS)
        try:
            results = asyncio.run(
                OutcomeVerifier(telemetry_producer=producer).run(
                    session_id, config.outcome_checks, container_id
                )
            )
        finally:
            producer.flush()
            producer.close()
        return {r.check_id: r.passed for r in results}

    @task()
    def teardown_session(**context: object) -> dict:
        from services.orchestrator.scenario_engine import ScenarioEngine  # noqa: PLC0415

        params = context["params"]
        session_id: str = params["session_id"]
        archive_dir_str: str = params.get("archive_dir", "")

        archive_dir = Path(archive_dir_str) if archive_dir_str else None
        engine = ScenarioEngine(api_base_url=_API_BASE_URL)
        result = asyncio.run(engine.teardown(session_id, archive_dir=archive_dir))

        return {
            "session_id": result.session_id,
            "state": result.state,
            "ended_at": result.ended_at.isoformat(),
            "duration_sec": result.duration_sec,
            "archived_log_path": result.archived_log_path,
        }

    run_outcome_checks() >> teardown_session()


orchid_scenario_teardown()
