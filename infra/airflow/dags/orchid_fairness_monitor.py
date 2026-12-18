"""Airflow DAG: orchid_fairness_monitor

Weekly fairness and drift monitor (Sprint 15, RESEARCH.md 5.7, ADR-010). Thin wrapper:
for every (tenant, scenario version) with fingerprints, builds the fairness report
(services/evaluator/fairness.py) and stores it in ``fairness_reports``. The latest report
feeds the Compliance Pack (GET /compliance/pack/{scenario_id}).

Read-only towards scoring: it never changes a score or a fingerprint, and it is the only
reader of candidate self-identification besides the on-demand API endpoint.
"""

import asyncio
import os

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
    def compute_reports() -> list[dict]:
        from sqlalchemy.ext.asyncio import (  # noqa: PLC0415
            async_sessionmaker,
            create_async_engine,
        )

        from services.api.compliance_repository import (  # noqa: PLC0415
            load_audit_records,
            save_report,
            tenant_scenarios,
        )
        from services.evaluator.baseline import load_distribution  # noqa: PLC0415
        from services.evaluator.fairness import fairness_report  # noqa: PLC0415

        db_url = os.environ.get(
            "TENANT_DB_URL", "postgresql+asyncpg://orchid:orchid@localhost:5432/orchid"
        )

        async def _run() -> list[dict]:
            engine = create_async_engine(db_url, pool_pre_ping=True)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            summary: list[dict] = []
            try:
                async with factory() as db:
                    for tenant_id, scenario_id in await tenant_scenarios(db):
                        records = await load_audit_records(db, tenant_id, scenario_id)
                        dist = load_distribution(scenario_id)
                        report = fairness_report(
                            records,
                            tenant_id=tenant_id,
                            scenario_id=scenario_id,
                            baseline_runs=dist.runs if dist else [],
                        )
                        await save_report(db, report)
                        summary.append({
                            "tenant_id": tenant_id,
                            "scenario_id": scenario_id,
                            "n_candidates": report.n_candidates,
                            "exploratory": report.exploratory,
                            "flags": len(report.flags),
                        })
            finally:
                await engine.dispose()
            return summary

        return asyncio.run(_run())

    compute_reports()


orchid_fairness_monitor()
