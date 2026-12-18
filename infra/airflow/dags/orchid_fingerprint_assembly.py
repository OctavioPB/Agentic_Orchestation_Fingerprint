"""Airflow DAG: orchid_fingerprint_assembly

Triggered after orchid_embedding_etl (or manually after SCENARIO_ENDED). Assembles the
fingerprint (recording the Shadow Agent calls to the session cassette, ADR-010) and
persists it to Neo4j and Postgres. Thin wrapper; logic in services/airflow_tasks.py.
"""

from datetime import UTC, datetime

from _orchid import run_orchid
from airflow.decorators import dag, task
from airflow.models.param import Param


@dag(
    dag_id="orchid_fingerprint_assembly",
    schedule=None,
    start_date=datetime(2025, 1, 1, tzinfo=UTC),
    catchup=False,
    tags=["orchid", "fingerprint", "evaluation"],
    params={
        "session_id": Param("", type="string", description="Candidate session UUID"),
        "session_data": Param(
            {}, type="object", description="Full session dict (events + metadata)"
        ),
        "skip_etl": Param(False, type="boolean", description="Skip embedding ETL if run"),
    },
)
def orchid_fingerprint_assembly() -> None:
    @task
    def assemble(**context: object) -> dict:
        return run_orchid("assemble_fingerprint", context["params"])

    @task
    def persist_to_neo4j(fingerprint: dict) -> dict:
        return run_orchid("persist_to_neo4j", {"fingerprint": fingerprint})

    @task
    def persist_to_postgres(fingerprint: dict) -> dict:
        """Save for API retrieval and webhook delivery."""
        return run_orchid("persist_to_postgres", {"fingerprint": fingerprint})

    fingerprint = assemble()
    persist_to_neo4j(fingerprint)
    persist_to_postgres(fingerprint)


orchid_fingerprint_assembly()
