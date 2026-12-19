"""Fingerprint assembly pipeline — orchestrates all evaluator components.

``assemble_fingerprint`` is the single entry point. It runs, in order:
  1. Embedding ETL → Qdrant (if not already done)
  2. Style classification via KNN over benchmark profiles
  3. Benchmark delta computation
  4. Shadow Agent evaluation (prompt scores, reasoning trace, style narrative)
  5. All six scoring functions
  6. Interaction graph and incident-phase strategy map from raw events
  7. Report markdown generation via a second Claude call

Returns a fully-populated ``OrchestraFingerprint``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import structlog

from services.evaluator.agents.faults import load_scenario_runtime
from services.evaluator.agents.genai_telemetry import llm_purpose
from services.evaluator.agents.llm_client import LLMClient
from services.evaluator.embedding_etl import EmbeddingETL
from services.evaluator.embeddings import (
    EmbeddingClient,
    compute_benchmark_delta,
    compute_centroid,
)
from services.evaluator.evidence import EVIDENCE_VERSION, build_evidence
from services.evaluator.fingerprint import (
    DimensionResult,
    FaultOutcome,
    GraphEdge,
    GraphNode,
    InteractionGraph,
    OrchestraFingerprint,
    ScoreSet,
    ScoringProvenance,
    StrategyMap,
)
from services.evaluator.process import strategy_map
from services.evaluator.qdrant_store import QdrantStore
from services.evaluator.report_grounding import ground_report, reviewer_enabled
from services.evaluator.scoring import (
    SCORING_VERSION,
    chaos_resilience,
    correction_velocity,
    decomposition_score,
    efficiency_ratio,
    extract_session_evidence,
    trust_calibration,
    verification,
)
from services.evaluator.shadow_agent import (
    _SHADOW_MODEL,
    SHADOW_RUBRIC_VERSION,
    ShadowAgent,
    default_samples,
)
from services.evaluator.shadow_agent import _SYSTEM_PROMPT as _SHADOW_SYSTEM_PROMPT
from services.evaluator.style_classifier import StyleClassifier

logger = structlog.get_logger(__name__)

_REPORT_MODEL = "claude-sonnet-4-6"
_BENCHMARKS_DIR = (
    Path(__file__).parent.parent.parent / "data" / "benchmarks" / "senior_engineer_profiles"
)

_REPORT_SYSTEM_PROMPT = """\
You are a technical assessment report writer for orchid, a next-generation
engineering leadership assessment platform.

You will receive a structured JSON summary of a candidate's assessment session.
Write a concise, professional 3–5 paragraph Markdown report for hiring reviewers.

Evidence and citations (mandatory):
- The input has an "evidence" list of numbered items (E1, E2, ...). End EVERY sentence
  with the ids it relies on, before the full stop: "... caught it within a minute [E5]."
  Use several ids when needed: [E2, E7].
- Only state what the cited items say. Copy figures (scores, intervals, times, counts)
  exactly from the cited items; do not compute new figures.
- A sentence without a citation, or with a figure its evidence does not contain, is
  deleted automatically, as is any sentence that mentions gender, age, ethnicity,
  religion, disability or personality, recommends hiring or rejecting, or judges code
  quality. Write "the candidate" and "they".
- Headings need no citation. Do not add an evidence list; it is appended for you.

Guidelines:
- Focus on HOW the candidate led their AI team, not technical correctness.
- Reference specific scores and what they signal about how the candidate works.
- If a style classification is in the evidence, name it as a classification, not a
  prediction about the person.
- Note the chaos event and how the candidate responded.
- End with 2–3 observations for the interviewers to explore, each tied to evidence.
- Use clear Markdown headings. Keep it under 500 words.
- Never use the candidate's name if it appears in the data — use "the candidate".
- A score whose status is "insufficient_evidence" has no value: say the session did not
  produce enough evidence for that dimension. Never guess or describe it as low or high.
- When a score's 90% interval is wider than 0.3, describe that dimension as tentative.
- If trust_profile is present, describe discernment (catching real agent errors) and
  tendency (over-trusting, balanced, over-skeptical) in plain language.
- If judge_reliability is "low" or "unknown" for a dimension, say the automated rating of
  that dimension was inconsistent and should be read as tentative.
- efficiency_ratio is the share of AI-solo runs the candidate's team beat (outcome first,
  then time); 0.5 means on par with the AI alone. Outcome checks describe whether the
  incident was resolved, never whether the candidate's code is good — do not comment on
  code quality.
- verification is how often the candidate checked AI output or their own changes before
  moving on. Describe it as a working habit, not as correctness.
- If strategy is present, describe how the candidate moved through incident phases
  (orient, diagnose, repair, verify), especially after the chaos event.
"""


# ---------------------------------------------------------------------------
# Session loader helpers
# ---------------------------------------------------------------------------


def load_session(session_data: dict) -> tuple[str, str, str, list[dict]]:
    """Extract (session_id, candidate_id, scenario_id, events) from raw dict."""
    return (
        session_data["session_id"],
        session_data["candidate_id"],
        session_data["scenario_id"],
        session_data["events"],
    )


# ---------------------------------------------------------------------------
# Interaction graph builder (pure — no LLM needed)
# ---------------------------------------------------------------------------


def build_interaction_graph(events: list[dict]) -> InteractionGraph:
    """Construct an InteractionGraph from raw telemetry events."""
    human_id = "human"
    agent_names: set[str] = set()
    edge_data: dict[tuple[str, str], dict] = {}

    for event in events:
        etype = event.get("event_type", "")
        payload = event.get("payload", {})
        agent = payload.get("agent")
        if not agent:
            continue

        agent_names.add(agent)

        if etype == "PROMPT_SENT":
            key = (human_id, agent)
            rec = edge_data.setdefault(key, {"messages": 0, "corrections": 0, "latencies": []})
            rec["messages"] += 1

        elif etype == "AGENT_RESPONSE":
            latency_ms = payload.get("latency_ms")
            key = (agent, human_id)
            rec = edge_data.setdefault(key, {"messages": 0, "corrections": 0, "latencies": []})
            rec["messages"] += 1
            if latency_ms is not None:
                rec["latencies"].append(float(latency_ms))

        elif etype == "CORRECTION_ISSUED":
            key = (human_id, agent)
            rec = edge_data.setdefault(key, {"messages": 0, "corrections": 0, "latencies": []})
            rec["corrections"] += 1

    nodes: list[GraphNode] = [GraphNode(id=human_id, label="Candidate", node_type="human")]
    for name in sorted(agent_names):
        nodes.append(GraphNode(id=name, label=name, node_type="agent", agent_name=name))

    edges: list[GraphEdge] = []
    for (source, target), rec in edge_data.items():
        avg_lat = (sum(rec["latencies"]) / len(rec["latencies"])) if rec["latencies"] else None
        edges.append(
            GraphEdge(
                source=source,
                target=target,
                message_count=rec["messages"],
                correction_count=rec["corrections"],
                avg_latency_ms=round(avg_lat, 1) if avg_lat is not None else None,
            )
        )

    return InteractionGraph(nodes=nodes, edges=edges)


# ---------------------------------------------------------------------------
# Main assembler
# ---------------------------------------------------------------------------


async def assemble_fingerprint(
    session_data: dict,
    llm_client: LLMClient,
    embedding_client: EmbeddingClient,
    qdrant_store: QdrantStore,
    *,
    benchmarks_dir: Path = _BENCHMARKS_DIR,
    skip_etl: bool = False,
    baselines_dir: Path | None = None,
    shadow_samples: int | None = None,
    report_reviewer: bool | None = None,
) -> OrchestraFingerprint:
    """Assemble a complete OrchestraFingerprint from a raw session dict.

    Parameters
    ----------
    session_data:    Raw session JSON dict (as stored in data/synthetic/).
    llm_client:      AnthropicLLMClient for Shadow Agent + report generation.
    embedding_client: OpenAIEmbeddingClient for ETL.
    qdrant_store:    QdrantStore for session vectors.
    benchmarks_dir:  Directory containing benchmark profile JSON files.
    skip_etl:        If True, assume embeddings are already in Qdrant (saves cost).
    baselines_dir:   AI-solo baseline directory; None = the recorded baselines.
    shadow_samples:  Shadow Agent k; None = ``ORCHID_SHADOW_SAMPLES`` or the default.
    report_reviewer: Run the optional LLM report reviewer; None = ``ORCHID_REPORT_REVIEWER``.
                     The last three exist so offline runs (golden suite, demo) can pin them.
    """
    session_id, candidate_id, scenario_id, events = load_session(session_data)

    logger.info(
        "fingerprint_assembly_start",
        session_id=session_id,
        scenario_id=scenario_id,
        events=len(events),
    )

    # ------------------------------------------------------------------
    # 1. Embedding ETL
    # ------------------------------------------------------------------
    if not skip_etl:
        etl = EmbeddingETL(embedding_client=embedding_client, qdrant_store=qdrant_store)
        etl_result = await etl.process_session(session_id, events)
        logger.info("fingerprint_etl_done", points=etl_result.points_upserted)
    else:
        logger.info("fingerprint_etl_skipped")

    # ------------------------------------------------------------------
    # 2. Style classification + benchmark delta
    # ------------------------------------------------------------------
    vectors = await qdrant_store.get_session_vectors(session_id)
    if vectors:
        session_centroid = compute_centroid(vectors)
        classifier = StyleClassifier.from_directory(benchmarks_dir)
        style_cluster = classifier.classify(session_centroid)

        benchmark_centroids = [p.centroid for p in classifier._profiles]  # noqa: SLF001
        b_delta = compute_benchmark_delta(session_centroid, benchmark_centroids)
    else:
        logger.warning("fingerprint_no_vectors", session_id=session_id)
        style_cluster = None
        b_delta = None

    # ------------------------------------------------------------------
    # 3. Shadow Agent evaluation
    # ------------------------------------------------------------------
    shadow = ShadowAgent(llm_client=llm_client, samples=shadow_samples)
    shadow_result = await shadow.evaluate(events)

    if shadow_result.style_cluster is not None and style_cluster is None:
        style_cluster = shadow_result.style_cluster

    # ------------------------------------------------------------------
    # 4. Scoring
    # ------------------------------------------------------------------
    # The fault script (scenario v2+) enables the labelled SDT / survival paths and echo
    # detection. v1 scenarios have none and fall back to the marked legacy formulas.
    fault_script = load_scenario_runtime(scenario_id).fault_script
    score_details: dict[str, DimensionResult] = {
        "efficiency_ratio": (
            efficiency_ratio(events, scenario_id, baselines_dir, seed=session_id)
            if baselines_dir is not None
            else efficiency_ratio(events, scenario_id, seed=session_id)
        ),
        "trust_calibration": trust_calibration(events, fault_script, seed=session_id),
        "correction_velocity": correction_velocity(events, fault_script, seed=session_id),
        "decomposition_score": decomposition_score(
            shadow_result.prompt_scores,
            seed=session_id,
            judge=shadow_result.judge_reliability,
        ),
        "chaos_resilience": chaos_resilience(events),
        "verification": verification(events, seed=session_id),
    }
    scores = ScoreSet(**{k: r.value for k, r in score_details.items()})

    # ------------------------------------------------------------------
    # 5. Interaction graph + strategy map (F8)
    # ------------------------------------------------------------------
    interaction_graph = build_interaction_graph(events)
    strategy = strategy_map(events)

    # ------------------------------------------------------------------
    # 6. Report markdown (second Claude call)
    # ------------------------------------------------------------------
    # Every report sentence must cite this catalogue; unsupported ones are removed
    # (Sprint 19, ADR-015).
    evidence = build_evidence(
        events,
        score_details,
        fault_script=fault_script,
        strategy=strategy,
        reasoning_trace=shadow_result.reasoning_trace,
        style_cluster=style_cluster,
    )
    draft = await _generate_report(
        llm_client=llm_client,
        session_id=session_id,
        scenario_id=scenario_id,
        score_details=score_details,
        style_narrative=shadow_result.style_narrative,
        strategy=_strategy_view(strategy),
        evidence=[{"id": it.id, "kind": it.kind, "text": it.label} for it in evidence],
    )
    grounded = await ground_report(
        draft,
        evidence,
        reviewer=(
            llm_client
            if (reviewer_enabled() if report_reviewer is None else report_reviewer)
            else None
        ),
    )
    report_md = grounded.markdown

    fingerprint = OrchestraFingerprint(
        session_id=session_id,
        candidate_id=candidate_id,
        scenario_id=scenario_id,
        scores=scores,
        style_cluster=style_cluster,
        reasoning_trace=shadow_result.reasoning_trace,
        interaction_graph=interaction_graph,
        benchmark_delta=b_delta,
        report_markdown=report_md,
        provenance=build_provenance(events, scenario_id, shadow_samples=shadow.samples),
        score_details=score_details,
        judge_reliability=shadow_result.judge_reliability,
        strategy_map=strategy,
        fault_outcomes=fault_outcomes(events, fault_script),
        report_grounding=grounded.grounding,
        evidence_version=EVIDENCE_VERSION,
        evidence=evidence,
    )

    logger.info(
        "fingerprint_assembly_complete",
        session_id=session_id,
        is_complete=fingerprint.is_complete,
        style_cluster=style_cluster,
    )
    return fingerprint


# ---------------------------------------------------------------------------
# Provenance (Sprint 11, ADR-005)
# ---------------------------------------------------------------------------

_VERSION_SUFFIX_RE = re.compile(r"_(v\d+)$")


def build_provenance(
    events: list[dict], scenario_id: str, *, shadow_samples: int | None = None
) -> ScoringProvenance:
    """Record which instrument versions scored this session. Pure; no I/O beyond env."""
    scenario_version: str | None = None
    for e in events:
        if e.get("event_type") == "SCENARIO_STARTED":
            scenario_version = e.get("payload", {}).get("scenario_version")
            break
    if scenario_version is None:
        m = _VERSION_SUFFIX_RE.search(scenario_id)
        scenario_version = m.group(1) if m else None

    fault_script_version: str | None = None
    delivered: list[str] = []
    for e in events:
        if e.get("event_type") != "AGENT_RESPONSE":
            continue
        payload = e.get("payload", {})
        fault_id = payload.get("injected_fault_id")
        if fault_id and fault_id not in delivered:
            delivered.append(fault_id)
            fault_script_version = fault_script_version or payload.get("fault_script_version")

    return ScoringProvenance(
        scoring_version=SCORING_VERSION,
        build_sha=os.getenv("ORCHID_BUILD_SHA", "unknown"),
        shadow_model_id=_SHADOW_MODEL,
        shadow_prompt_sha256=hashlib.sha256(_SHADOW_SYSTEM_PROMPT.encode("utf-8")).hexdigest(),
        report_model_id=_REPORT_MODEL,
        scenario_version=scenario_version,
        fault_script_version=fault_script_version,
        delivered_fault_ids=delivered,
        shadow_rubric_version=SHADOW_RUBRIC_VERSION,
        shadow_samples=shadow_samples if shadow_samples is not None else default_samples(),
    )


def fault_outcomes(events: list[dict], fault_script) -> list[FaultOutcome]:  # type: ignore[no-untyped-def]
    """Caught/missed per delivered fault, from the same evidence trust_calibration uses."""
    if fault_script is None:
        return []
    out: list[FaultOutcome] = []
    for fe in extract_session_evidence(events, fault_script).faults:
        delay = None
        if fe.caught and fe.delivered_at is not None:
            delay = round((fe.first_correction_at - fe.delivered_at).total_seconds(), 1)
        out.append(FaultOutcome(fault_id=fe.fault_id, caught=fe.caught, seconds_to_catch=delay))
    return out


# ---------------------------------------------------------------------------
# Report generation helper
# ---------------------------------------------------------------------------


def _report_view(result: DimensionResult) -> dict:  # type: ignore[type-arg]
    """What the report writer sees per dimension: value, interval, status, trust profile."""
    view: dict = {  # type: ignore[type-arg]
        "value": result.value,
        "interval_90": ([result.ci_low, result.ci_high] if result.ci_low is not None else None),
        "status": result.status,
        "reason": result.reason,
        "legacy_method": result.method.startswith("legacy_"),
    }
    if "judge_reliability" in result.details:
        view["judge_reliability"] = result.details["judge_reliability"]
    if "quadrant" in result.details:
        view["trust_profile"] = {
            k: result.details[k]
            for k in ("hit_rate", "false_alarm_rate", "discernment", "tendency")
        }
    return view


def _strategy_view(strategy: StrategyMap | None) -> dict | None:  # type: ignore[type-arg]
    """Compact phase summary for the report writer: phase shares and the collapsed path."""
    if strategy is None:
        return None
    return {
        "phase_share": strategy.phase_share,
        "phase_path": [seg.phase for seg in strategy.segments][:30],
        "chaos_at_sec": strategy.chaos_at_sec,
    }


async def _generate_report(
    llm_client: LLMClient,
    session_id: str,
    scenario_id: str,
    score_details: dict[str, DimensionResult],
    style_narrative: str,
    strategy: dict | None = None,  # type: ignore[type-arg]
    evidence: list[dict] | None = None,  # type: ignore[type-arg]
) -> str:
    # The style classification and the Shadow Agent's reasoning trace reach the writer
    # as citable evidence items; style_narrative is context only (uncitable).
    summary = {
        "session_id": session_id,
        "scenario_id": scenario_id,
        "scores": {name: _report_view(r) for name, r in score_details.items()},
        "style_narrative": style_narrative,
        "strategy": strategy,
        "evidence": evidence or [],
    }

    messages = [
        {"role": "system", "content": _REPORT_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                "Generate the assessment report for the following session:\n\n"
                + json.dumps(summary, indent=2)
            ),
        },
    ]

    with llm_purpose("report"):
        response = await llm_client.acomplete(
            messages=messages,
            model=_REPORT_MODEL,
            max_tokens=1400,
        )

    logger.info(
        "report_generation_complete",
        model_version=response.model,
        latency_ms=response.latency_ms,
        token_count=response.total_tokens,
    )
    return response.content
