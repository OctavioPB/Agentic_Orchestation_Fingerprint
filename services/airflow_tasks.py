"""The body of every orchid Airflow task, as plain functions.

Airflow 2.x pins SQLAlchemy < 2.0 and orchid's services need SQLAlchemy 2.0, so orchid
code cannot be imported inside the Airflow interpreter. Each DAG task instead runs one
function from this module in orchid's own virtualenv through ``services.airflow_runner``
(a subprocess speaking JSON on stdin/stdout). DAG files therefore contain only the DAG
definition (CLAUDE.md §5.3) and these functions are testable without Airflow.

Every task takes ``params: dict`` and returns a JSON-serialisable dict.
Environment (set by docker-compose for the Airflow services):

    ORCHID_API_BASE_URL, KAFKA_BOOTSTRAP_SERVERS, TENANT_DB_URL, QDRANT_HOST/PORT/API_KEY,
    NEO4J_URI/USER/PASSWORD, OPENAI_API_KEY, ANTHROPIC_API_KEY, ORCHID_SANDBOX_NETWORK,
    DOCKER_HOST (the restricted docker-socket-proxy).
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

Params = dict[str, Any]


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _api_base() -> str:
    return _env("ORCHID_API_BASE_URL", "http://api:8000")


def _kafka() -> str:
    return _env("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")


def _db_url() -> str:
    return _env("TENANT_DB_URL", "postgresql+asyncpg://orchid:orchid@localhost:5432/orchid")


# ---------------------------------------------------------------------------
# Scenario lifecycle
# ---------------------------------------------------------------------------


def provision_key(params: Params) -> str | None:
    """Idempotency-Key for POST /sessions (ADR-023). Derived from the Airflow run, so a
    retried or cleared task gets the session its first try created instead of a second one."""
    if params.get("idempotency_key"):
        return str(params["idempotency_key"])
    if params.get("run_id"):
        return f"airflow:orchid_scenario_provision:{params['run_id']}"
    return None


def provision_session(params: Params) -> dict:
    """Create the session and bind it to the candidate's sandbox (``container_id``), so the
    terminal hook records CODE_EXECUTED for it. Without a container the session still
    starts, but its commands are not recorded: the result says so.

    ``template_id`` instead of ``scenario_id`` lets the API assign the form (ADR-022)."""
    from services.orchestrator.sandbox_session import bind_session
    from services.orchestrator.scenario_engine import ScenarioEngine

    engine = ScenarioEngine(api_base_url=_api_base())
    tenant = params.get("tenant_id", "default")
    key = provision_key(params)
    if params.get("template_id"):
        call = engine.provision_from_template(
            params["template_id"],
            params["candidate_id"],
            tenant,
            field_test=bool(params.get("field_test", False)),
            idempotency_key=key,
        )
    else:
        call = engine.provision(
            params["scenario_id"], params["candidate_id"], tenant, idempotency_key=key
        )
    result = asyncio.run(call)
    container_id = params.get("container_id") or ""
    if container_id:
        asyncio.run(bind_session(container_id, result.session_id))
    return {
        "session_id": result.session_id,
        "scenario_id": result.scenario_id,
        "state": result.state,
        "started_at": result.started_at.isoformat(),
        "command_telemetry": "bound" if container_id else "not_bound (no container_id)",
    }


def chaos_inject(params: Params) -> dict:
    """Wait for the trigger time, emit CHAOS_INJECTED, then land the fault (Rule 3)."""
    from services.orchestrator.chaos_engine import ChaosEngine
    from services.orchestrator.scenario_engine import ScenarioEngine
    from services.telemetry.producer import TelemetryProducer

    started_at = datetime.fromisoformat(params["started_at"])
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    config = ScenarioEngine(api_base_url=_api_base()).load_config(params["scenario_id"])
    producer = TelemetryProducer(_kafka())
    try:
        result = asyncio.run(
            ChaosEngine(telemetry_producer=producer).execute(
                session_id=params["session_id"],
                chaos_config=config.chaos_config,
                started_at=started_at,
                container_id=params["container_id"],
            )
        )
    finally:
        producer.flush()
        producer.close()
    return {
        "session_id": result.session_id,
        "chaos_type": result.chaos_type,
        "kafka_emitted_at": result.kafka_emitted_at.isoformat(),
        "executed_at": result.executed_at.isoformat(),
        "outcome": result.outcome,
        "detail": result.detail,
    }


def run_outcome_checks(params: Params) -> dict:
    from services.orchestrator.outcome_verifier import OutcomeVerifier
    from services.orchestrator.scenario_engine import ScenarioEngine
    from services.telemetry.producer import TelemetryProducer

    scenario_id = params.get("scenario_id", "")
    container_id = params.get("container_id", "")
    if not scenario_id or not container_id:
        return {"skipped": "scenario_id or container_id not provided"}
    config = ScenarioEngine(api_base_url=_api_base()).load_config(scenario_id)
    if config.outcome_checks is None:
        return {"skipped": f"{scenario_id} declares no outcome checks"}
    producer = TelemetryProducer(_kafka())
    try:
        results = asyncio.run(
            OutcomeVerifier(telemetry_producer=producer).run(
                params["session_id"], config.outcome_checks, container_id
            )
        )
    finally:
        producer.flush()
        producer.close()
    return {r.check_id: r.passed for r in results}


def teardown_session(params: Params) -> dict:
    """End the session (SCENARIO_ENDED) and unbind it from the sandbox. Runs *before* the
    outcome checks, as in AI-solo runs, so both sides' durations stop at the same point
    (ADR-009) and a failing check can never leave a session open."""
    from services.orchestrator.sandbox_session import unbind_session
    from services.orchestrator.scenario_engine import ScenarioEngine

    archive = params.get("archive_dir") or ""
    engine = ScenarioEngine(api_base_url=_api_base())
    container_id = params.get("container_id") or ""
    if container_id:
        asyncio.run(unbind_session(container_id))
    result = asyncio.run(
        engine.teardown(params["session_id"], archive_dir=Path(archive) if archive else None)
    )
    return {
        "session_id": result.session_id,
        "state": result.state,
        "ended_at": result.ended_at.isoformat(),
        "duration_sec": result.duration_sec,
        "archived_log_path": result.archived_log_path,
    }


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def _qdrant():  # type: ignore[no-untyped-def]
    from services.evaluator.qdrant_store import QdrantStore

    return QdrantStore(
        host=_env("QDRANT_HOST", "localhost"),
        port=int(_env("QDRANT_PORT", "6333")),
        api_key=os.environ.get("QDRANT_API_KEY"),
    )


def embed_and_store(params: Params) -> dict:
    from services.evaluator.embedding_etl import EmbeddingETL
    from services.evaluator.embeddings import OpenAIEmbeddingClient

    etl = EmbeddingETL(
        embedding_client=OpenAIEmbeddingClient(api_key=os.environ.get("OPENAI_API_KEY")),
        qdrant_store=_qdrant(),
    )
    result = asyncio.run(etl.process_session(params["session_id"], params["events"]))
    return {
        "session_id": result.session_id,
        "total_events": result.total_events,
        "embeddable_events": result.embeddable_events,
        "points_upserted": result.points_upserted,
        "token_count": result.token_count,
        "latency_ms": result.latency_ms,
        "errors": result.errors,
    }


def assemble_fingerprint(params: Params) -> dict:
    from services.evaluator.agents.cassette import FileCassetteStore, RecordingLLMClient
    from services.evaluator.agents.llm_client import AnthropicLLMClient
    from services.evaluator.embeddings import OpenAIEmbeddingClient
    from services.evaluator.fingerprint_assembler import assemble_fingerprint as assemble

    session_data: dict = params["session_data"]
    # Record the Shadow Agent + report calls (ADR-010) for offline re-scoring.
    llm = RecordingLLMClient(
        AnthropicLLMClient(api_key=os.environ["ANTHROPIC_API_KEY"]),
        FileCassetteStore(),
        session_id=session_data["session_id"],
        channel="scoring",
    )
    fp = asyncio.run(
        assemble(
            session_data=session_data,
            llm_client=llm,
            embedding_client=OpenAIEmbeddingClient(api_key=os.environ.get("OPENAI_API_KEY")),
            qdrant_store=_qdrant(),
            skip_etl=bool(params.get("skip_etl", False)),
        )
    )
    return json.loads(fp.model_dump_json())


def persist_to_neo4j(params: Params) -> dict:
    from services.evaluator.fingerprint import OrchestraFingerprint
    from services.evaluator.neo4j_store import Neo4jStore

    fp = OrchestraFingerprint(**params["fingerprint"])
    store = Neo4jStore(
        uri=_env("NEO4J_URI", "bolt://localhost:7687"),
        user=_env("NEO4J_USER", "neo4j"),
        password=_env("NEO4J_PASSWORD", "password"),
    )
    try:
        store.persist_fingerprint(fp)
    finally:
        store.close()
    return {
        "session_id": fp.session_id,
        "is_complete": fp.is_complete,
        "style_cluster": fp.style_cluster,
    }


def persist_to_postgres(params: Params) -> dict:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from services.api.fingerprint_repository import save_fingerprint
    from services.api.webhooks import deliver_fingerprint

    fp: dict = params["fingerprint"]
    session_id: str = fp["session_id"]

    async def _run() -> str:
        engine = create_async_engine(_db_url(), pool_pre_ping=True)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                row = (
                    await db.execute(
                        text("SELECT tenant_id FROM sessions WHERE session_id = :sid"),
                        {"sid": session_id},
                    )
                ).fetchone()
                tenant_id: str = row[0] if row else "default"
                await save_fingerprint(db, session_id, tenant_id, fp)
                await deliver_fingerprint(fp, db)
                return tenant_id
        finally:
            await engine.dispose()

    return {"session_id": session_id, "tenant_id": asyncio.run(_run())}


def fairness_monitor(params: Params) -> dict:
    """One fairness report per (tenant, scenario) with fingerprints (ADR-010)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from services.api.compliance_repository import (
        load_audit_records,
        save_report,
        tenant_scenarios,
    )
    from services.evaluator.baseline import load_distribution
    from services.evaluator.fairness import fairness_report

    async def _run() -> list[dict]:
        engine = create_async_engine(_db_url(), pool_pre_ping=True)
        out: list[dict] = []
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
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
                    out.append(
                        {
                            "tenant_id": tenant_id,
                            "scenario_id": scenario_id,
                            "n_candidates": report.n_candidates,
                            "exploratory": report.exploratory,
                            "flags": len(report.flags),
                        }
                    )
        finally:
            await engine.dispose()
        return out

    return {"reports": asyncio.run(_run())}


def psychometric_calibration(params: Params) -> dict:
    """One MFRM scale + per-scenario latent profiles per tenant (ADR-012)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from services.api.psychometrics_repository import (
        load_sessions,
        save_calibration,
        tenants_with_fingerprints,
    )
    from services.evaluator.psychometrics import build_report
    from services.orchestrator.aig import load_variant_radicals

    radicals = load_variant_radicals()

    async def _run() -> list[dict]:
        engine = create_async_engine(_db_url(), pool_pre_ping=True)
        out: list[dict] = []
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                for tenant_id in await tenants_with_fingerprints(db):
                    report = build_report(
                        await load_sessions(db, tenant_id),
                        tenant_id=tenant_id,
                        variant_radicals=radicals,
                    )
                    await save_calibration(db, report)
                    out.append(
                        {
                            "tenant_id": tenant_id,
                            "n_persons": report.mfrm.n_persons,
                            "mfrm_status": report.mfrm.status,
                            "linking_design": report.mfrm.linking_design,
                            "profiles": {sid: m.k for sid, m in report.profiles.items()},
                            "forms": {tid: f.model.status for tid, f in report.forms.items()},
                        }
                    )
        finally:
            await engine.dispose()
        return out

    return {"calibrations": asyncio.run(_run())}


# ---------------------------------------------------------------------------
# AI-solo baseline (ADR-009 §8)
# ---------------------------------------------------------------------------


def ai_solo_run(params: Params) -> dict:
    from services.evaluator.agents.llm_client import OpenAILLMClient
    from services.orchestrator.ai_solo import (
        DEFAULT_TRAFFIC_INTERVAL_SEC,
        AiSoloConfig,
        AiSoloRunner,
        SandboxLauncher,
        TrafficFeeder,
        record_result,
    )
    from services.orchestrator.scenario_engine import ScenarioEngine
    from services.telemetry.producer import TelemetryProducer

    scenario = ScenarioEngine().load_config(params["scenario_id"])
    if scenario.outcome_checks is None:
        raise ValueError(f"{scenario.scenario_id} declares no outcome checks")
    overrides = {"model": params["model"]} if params.get("model") else {}
    config = AiSoloConfig.for_scenario(scenario, **overrides)
    network = params.get("network") or os.environ.get("ORCHID_SANDBOX_NETWORK") or None

    async def _run() -> dict:
        run_id = f"ai-solo-{scenario.scenario_id}-{uuid.uuid4().hex[:8]}"
        launcher = SandboxLauncher()
        producer = TelemetryProducer(_kafka())
        feeder = TrafficFeeder(
            producer, float(params.get("traffic_interval_sec") or DEFAULT_TRAFFIC_INTERVAL_SEC)
        )
        container_id = await launcher.start(scenario, run_id, network)
        feeder.start()
        try:
            result = await AiSoloRunner(
                llm=OpenAILLMClient(api_key=os.environ["OPENAI_API_KEY"]),
                telemetry_producer=producer,
            ).run(scenario, container_id, config, run_id=run_id)
        finally:
            await feeder.stop()
            await launcher.stop(container_id)
            producer.flush()
            producer.close()
        recorded = None
        if params.get("record", True) and result.recordable:
            recorded = len(record_result(result, traffic=feeder.meta()).runs)
        return {
            "run_id": result.run_id,
            "end_reason": result.end_reason,
            "duration_sec": result.duration_sec,
            "checks": result.checks,
            "llm_calls": result.llm_calls,
            "total_tokens": result.total_tokens,
            "traffic_events": feeder.sent,
            "distribution_runs": recorded,
        }

    return asyncio.run(_run())


def ping(params: Params) -> dict:
    """Health check for the runner wiring (used by tests and the image build)."""
    return {"ok": True, "echo": params}


TASKS: dict[str, Callable[[Params], dict]] = {
    f.__name__: f
    for f in (
        provision_session,
        chaos_inject,
        run_outcome_checks,
        teardown_session,
        embed_and_store,
        assemble_fingerprint,
        persist_to_neo4j,
        persist_to_postgres,
        fairness_monitor,
        psychometric_calibration,
        ai_solo_run,
        ping,
    )
}
