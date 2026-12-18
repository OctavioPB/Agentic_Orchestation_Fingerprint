"""Airflow DAG: orchid_ai_solo_baseline

One DAG run = one AI-solo baseline run of a scenario version (ADR-009). Thin wrapper — all
logic lives in services/orchestrator/ai_solo.py. Chaos is injected by ChaosEngine inside
this DAG task, concurrently with the AI agent, so Rule 3 holds (chaos is DAG-triggered and
CHAOS_INJECTED is emitted before the fault lands).

Steps: start a fresh sandbox container → run the AI alone (with chaos) → outcome checks →
archive the events and append the run to
data/scenarios/agents/baseline/<scenario_id>_ai_solo_runs.json → remove the container.

Trigger parameters:
    scenario_id  (str)  — required; must declare outcome_checks (v2+)
    model        (str)  — optional; defaults to the sub-agent model
    network      (str)  — optional docker network for the sandbox (Kafka/Qdrant reachable);
                          defaults to ORCHID_SANDBOX_NETWORK
    record       (bool) — append to the distribution (default true)

Twenty runs (the minimum to score efficiency) — up to 4 run concurrently:
    for i in $(seq 1 20); do
      airflow dags trigger orchid_ai_solo_baseline \\
          --conf '{"scenario_id": "scenario_corrupted_warehouse_v2"}'
    done

Requires OPENAI_API_KEY (each run makes up to ~80 model calls).
"""

import asyncio
import os

from airflow.decorators import dag, task
from airflow.utils.dates import days_ago

_KAFKA_BROKERS = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
_DEFAULT_NETWORK = os.getenv("ORCHID_SANDBOX_NETWORK", "")


@dag(
    dag_id="orchid_ai_solo_baseline",
    schedule=None,
    start_date=days_ago(1),
    catchup=False,
    max_active_runs=4,
    tags=["orchid", "baseline", "ai-solo"],
    params={"scenario_id": "", "model": "", "network": "", "record": True},
)
def orchid_ai_solo_baseline() -> None:
    """Runs one AI-solo session of a scenario version and records it as a baseline run."""

    @task(execution_timeout=None)
    def run_ai_solo(**context: object) -> dict:
        from services.evaluator.agents.llm_client import OpenAILLMClient  # noqa: PLC0415
        from services.orchestrator.ai_solo import (  # noqa: PLC0415
            AiSoloConfig,
            AiSoloRunner,
            SandboxLauncher,
            record_result,
        )
        from services.orchestrator.scenario_engine import ScenarioEngine  # noqa: PLC0415
        from services.telemetry.producer import TelemetryProducer  # noqa: PLC0415

        params = context["params"]
        scenario = ScenarioEngine().load_config(params["scenario_id"])
        if scenario.outcome_checks is None:
            raise ValueError(f"{scenario.scenario_id} declares no outcome checks")
        overrides = {"model": params["model"]} if params.get("model") else {}
        config = AiSoloConfig.for_scenario(scenario, **overrides)
        network = params.get("network") or _DEFAULT_NETWORK or None

        async def _run() -> dict:
            import uuid  # noqa: PLC0415

            run_id = f"ai-solo-{scenario.scenario_id}-{uuid.uuid4().hex[:8]}"
            launcher = SandboxLauncher()
            producer = TelemetryProducer(_KAFKA_BROKERS)
            container_id = await launcher.start(scenario, run_id, network)
            try:
                runner = AiSoloRunner(
                    llm=OpenAILLMClient(api_key=os.environ["OPENAI_API_KEY"]),
                    telemetry_producer=producer,
                )
                result = await runner.run(scenario, container_id, config, run_id=run_id)
            finally:
                await launcher.stop(container_id)
                producer.flush()
                producer.close()
            recorded = None
            if params.get("record", True) and result.recordable:
                recorded = len(record_result(result).runs)
            return {
                "run_id": result.run_id,
                "end_reason": result.end_reason,
                "duration_sec": result.duration_sec,
                "checks": result.checks,
                "llm_calls": result.llm_calls,
                "total_tokens": result.total_tokens,
                "distribution_runs": recorded,
            }

        return asyncio.run(_run())

    run_ai_solo()


orchid_ai_solo_baseline()
