"""Airflow DAG: orchid_embedding_etl

Triggered on SCENARIO_ENDED. Embeds PROMPT_SENT and CORRECTION_ISSUED events of a session
and upserts them into Qdrant. Thin wrapper; logic in
services/airflow_tasks.py::embed_and_store → services/evaluator/embedding_etl.py.
"""

from datetime import UTC, datetime

from _orchid import run_orchid
from airflow.decorators import dag, task
from airflow.models.param import Param


@dag(
    dag_id="orchid_embedding_etl",
    schedule=None,
    start_date=datetime(2025, 1, 1, tzinfo=UTC),
    catchup=False,
    tags=["orchid", "embeddings", "etl"],
    params={
        "session_id": Param("", type="string", description="Candidate session UUID"),
        "scenario_id": Param("", type="string", description="Scenario identifier"),
        "events": Param(
            [], type="array", description="List of telemetry event dicts (from Kafka)"
        ),
    },
)
def orchid_embedding_etl() -> None:
    @task
    def embed_and_store(**context: object) -> dict:
        return run_orchid("embed_and_store", context["params"])

    embed_and_store()


orchid_embedding_etl()
