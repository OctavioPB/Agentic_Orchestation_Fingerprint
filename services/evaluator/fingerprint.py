"""OrchestraFingerprint — the final output of one assessment session.

This is the canonical domain model per CLAUDE.md §4.2. All five scores are
optional (None) at construction time; scoring logic (Sprint 7) fills them in.

``ChaosResilienceMarkers`` captures the raw timing signals needed by the
``chaos_resilience`` scorer. It lives here because it travels with the
fingerprint through the assembly pipeline.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Score set
# ---------------------------------------------------------------------------


class ScoreSet(BaseModel):
    """All five orchestration scores.

    Values are in [0, 1] when present. None means the scorer has not run yet.
    """

    efficiency_ratio: float | None = None
    trust_calibration: float | None = None
    correction_velocity: float | None = None
    decomposition_score: float | None = None
    chaos_resilience: float | None = None
    # Sprint 14 (F1, ADR-009): did the candidate check AI output and their own changes?
    verification: float | None = None


# ---------------------------------------------------------------------------
# Chaos timing markers (input to chaos_resilience scorer in Sprint 7)
# ---------------------------------------------------------------------------


class ChaosResilienceMarkers(BaseModel):
    """Raw timing evidence collected around the chaos injection event.

    The scorer (Sprint 7) uses these timestamps to compute the score:
        chaos_resilience = f(first_response_latency, recovery_duration_sec,
                             scenario_median_recovery)
    """

    chaos_type: str
    chaos_injected_at: datetime
    first_response_at: datetime | None = None
    recovery_completed_at: datetime | None = None

    @property
    def first_response_latency_sec(self) -> float | None:
        if self.first_response_at is None:
            return None
        return (self.first_response_at - self.chaos_injected_at).total_seconds()

    @property
    def recovery_duration_sec(self) -> float | None:
        if self.recovery_completed_at is None:
            return None
        return (self.recovery_completed_at - self.chaos_injected_at).total_seconds()


# ---------------------------------------------------------------------------
# Interaction graph node / edge models
# ---------------------------------------------------------------------------


class GraphNode(BaseModel):
    id: str
    label: str
    node_type: Literal["human", "agent"]
    agent_name: str | None = None


class GraphEdge(BaseModel):
    source: str
    target: str
    message_count: int
    correction_count: int
    avg_latency_ms: float | None = None

    @property
    def correction_rate(self) -> float:
        if self.message_count == 0:
            return 0.0
        return self.correction_count / self.message_count


class InteractionGraph(BaseModel):
    nodes: list[GraphNode] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Fingerprint
# ---------------------------------------------------------------------------


_StyleCluster = Literal["architect", "executor", "debugger", "delegator"]


class DimensionResult(BaseModel):
    """One dimension's score with its uncertainty and the evidence behind it (Sprint 12).

    ``value`` is None exactly when ``status == "insufficient_evidence"``: absence of
    evidence is never reported as an average score. ``ci_low``/``ci_high`` form a 90%
    bootstrap percentile interval when the dimension has resamplable evidence units.
    """

    value: float | None
    status: Literal["scored", "insufficient_evidence"]
    method: str
    n_evidence: int = 0
    ci_low: float | None = None
    ci_high: float | None = None
    reason: str | None = None
    # Method-specific diagnostics (e.g. hit/false-alarm counts, d′, RMST seconds).
    details: dict[str, float | int | str | None] = Field(default_factory=dict)


class JudgeReliability(BaseModel):
    """How consistent the Shadow Agent was with itself on this session (Sprint 13, ADR-007).

    The Shadow Agent is sampled ``samples_used`` times; each prompt's sub-scores are the
    median across samples. ``alpha_ordinal`` is Krippendorff's alpha between the samples
    over every (prompt, sub-dimension) unit. It measures self-consistency only; agreement
    with human SMEs is measured separately on the calibration set (Calibration Studio).
    """

    model_id: str
    rubric_version: str
    samples_requested: int
    samples_used: int
    n_units: int = 0
    alpha_ordinal: float | None = None
    band: Literal["high", "adequate", "low", "unknown"] = "unknown"
    # Mean over prompts of the widest max-min range across the three sub-dimensions (0-10).
    mean_spread: float | None = None
    # Share of samples that voted for the reported style cluster.
    style_agreement: float | None = None


class StrategySegment(BaseModel):
    """A run of consecutive candidate actions decoded into the same incident phase."""

    phase: str
    start_sec: float
    end_sec: float
    n_actions: int


class StrategyMap(BaseModel):
    """How the candidate moved through incident phases (Sprint 14, F8, ADR-009).

    Candidate actions (prompts, corrections, terminal commands) are decoded into latent
    phases with a hidden Markov model whose parameters are expert-specified and versioned
    (``model_version``) until beta data allows fitting them. ``reference_path`` is the
    incident methodology the chaos dimension checks against; it is a reference process,
    not a profile of real senior engineers.
    """

    model_version: str
    phases: list[str]
    reference_path: list[str]
    segments: list[StrategySegment] = Field(default_factory=list)
    # transitions[from][to] = count of consecutive-action phase changes (self-loops included)
    transitions: dict[str, dict[str, int]] = Field(default_factory=dict)
    # Share of actions decoded into each phase.
    phase_share: dict[str, float] = Field(default_factory=dict)
    n_actions: int = 0
    session_sec: float | None = None
    chaos_at_sec: float | None = None


class EvidenceItem(BaseModel):
    """One citable fact about a session (Sprint 19, ADR-015).

    Built only from structured fields (event types, agents, ids, times, scores), never
    from text the candidate typed, so it cannot carry prompt injections or secrets into
    the report writer.
    """

    id: str
    kind: Literal[
        "score",
        "fault",
        "false_alarms",
        "correction",
        "chaos",
        "first_response",
        "verification",
        "outcome",
        "prompts",
        "phases",
        "session",
        "judge",
    ]
    label: str
    event_ids: list[str] = Field(default_factory=list)
    at_sec: float | None = None
    facts: dict[str, float | int | str | None] = Field(default_factory=dict)


class RemovedClaim(BaseModel):
    """A report sentence the grounding check removed. The text itself is not kept: it may
    hold exactly the language that was removed."""

    rule: Literal[
        "uncited",
        "unknown_evidence",
        "unsupported_number",
        "protected_attribute",
        "personality_judgement",
        "hiring_recommendation",
        "code_quality",
        "not_entailed",
    ]
    cited: list[str] = Field(default_factory=list)


class ReportGrounding(BaseModel):
    """How the narrative report was checked against the session's evidence (ADR-015).

    * ``grounded``: the writer's report, with every unsupported sentence removed.
    * ``fallback``: too much was removed (or nothing usable came back), so the report is a
      deterministic summary built from the evidence alone.
    """

    version: str
    status: Literal["grounded", "fallback"]
    claims_total: int = 0
    claims_kept: int = 0
    removed: list[RemovedClaim] = Field(default_factory=list)
    reviewer: Literal["off", "applied", "failed"] = "off"
    # The evidence the final report cites, so the report can be audited on its own.
    evidence: list[EvidenceItem] = Field(default_factory=list)


class FaultOutcome(BaseModel):
    """Whether one delivered scripted fault was caught (Sprint 15). Feeds DIF analysis.

    Carries the fault id only — never the mutation — so it is safe to aggregate.
    """

    fault_id: str
    caught: bool
    seconds_to_catch: float | None = None


class ScoringProvenance(BaseModel):
    """Everything needed to reproduce or audit how a fingerprint was scored (ADR-005).

    Two fingerprints are only comparable when their scoring_version, shadow model,
    shadow prompt hash and scenario/fault-script versions match (or are equated).
    """

    scoring_version: str
    # Deployment build identifier (e.g. git SHA), from ORCHID_BUILD_SHA; "unknown" if unset.
    build_sha: str = "unknown"
    shadow_model_id: str
    shadow_prompt_sha256: str
    report_model_id: str
    scenario_version: str | None = None
    fault_script_version: str | None = None
    # Faults actually delivered to the candidate in this session, in delivery order.
    # Undelivered faults (target never appeared) are absent by design.
    delivered_fault_ids: list[str] = Field(default_factory=list)
    # Shadow Agent protocol (Sprint 13). None for fingerprints assembled earlier.
    shadow_rubric_version: str | None = None
    shadow_samples: int | None = None


class OrchestraFingerprint(BaseModel):
    """The complete orchestration fingerprint for one candidate session.

    Assembled by ``assemble_fingerprint()`` in Sprint 7. Fields are None until
    the corresponding pipeline stage runs. Persisted to Postgres and Neo4j.
    """

    session_id: str
    candidate_id: str
    scenario_id: str

    scores: ScoreSet = Field(default_factory=ScoreSet)

    # Raw chaos timing signals — populated at chaos injection time (Sprint 5)
    # Used by chaos_resilience scorer in Sprint 7
    chaos_markers: ChaosResilienceMarkers | None = None

    style_cluster: _StyleCluster | None = None

    # Reconstructed thought-tree from Shadow Agent (Sprint 7)
    reasoning_trace: list[str] = Field(default_factory=list)

    # Nodes + edges for dashboard rendering (Sprint 7 / Sprint 9)
    interaction_graph: InteractionGraph = Field(default_factory=InteractionGraph)

    # Cosine distance from senior engineer benchmark profiles (Sprint 6)
    benchmark_delta: float | None = None

    # Human-readable narrative (Sprint 7 — second LLM call)
    report_markdown: str | None = None

    # How this fingerprint was scored (Sprint 11). None for fingerprints assembled earlier.
    provenance: ScoringProvenance | None = None

    # Per-dimension value, interval, status and evidence (Sprint 12). Keyed by the
    # ScoreSet field name. Empty for fingerprints assembled before scoring v2.0.0.
    score_details: dict[str, DimensionResult] = Field(default_factory=dict)

    # Shadow Agent self-consistency on this session (Sprint 13). None before scoring 2.1.0
    # or when no prompt could be scored.
    judge_reliability: JudgeReliability | None = None

    # Incident-phase map of the session (Sprint 14, F8). None before scoring 3.0.0 or when
    # the session has no candidate actions.
    strategy_map: StrategyMap | None = None

    # Per-fault caught/missed (Sprint 15). Empty on v1 scenarios and before Sprint 15.
    # Read by the fairness monitor for differential item functioning (DIF).
    fault_outcomes: list[FaultOutcome] = Field(default_factory=list)

    # How report_markdown was checked against session evidence (Sprint 19). None on
    # fingerprints assembled before Sprint 19.
    report_grounding: ReportGrounding | None = None

    # The full evidence catalogue (Sprint 20, ADR-016). ``report_grounding.evidence`` holds
    # only the items the report cites; the interview guide needs all of them. Rebuilt from
    # the events on every assembly, so it survives an offline rescore. Empty before
    # Sprint 20.
    evidence_version: str | None = None
    evidence: list[EvidenceItem] = Field(default_factory=list)

    # ------------------------------------------------------------------
    # Convenience helpers
    # ------------------------------------------------------------------

    @property
    def is_complete(self) -> bool:
        """True when every score (six since scoring 3.0.0) and the style cluster are set."""
        s = self.scores
        return (
            all(
                v is not None
                for v in (
                    s.efficiency_ratio,
                    s.trust_calibration,
                    s.correction_velocity,
                    s.decomposition_score,
                    s.chaos_resilience,
                    s.verification,
                )
            )
            and self.style_cluster is not None
        )

    def record_chaos_injection(self, chaos_type: str, injected_at: datetime) -> None:
        """Called immediately after CHAOS_INJECTED event is emitted."""
        self.chaos_markers = ChaosResilienceMarkers(
            chaos_type=chaos_type,
            chaos_injected_at=injected_at,
        )

    def record_chaos_first_response(self, at: datetime) -> None:
        """Called when the first PROMPT_SENT arrives after CHAOS_INJECTED."""
        if self.chaos_markers is not None and self.chaos_markers.first_response_at is None:
            self.chaos_markers.first_response_at = at

    def record_chaos_recovery(self, at: datetime) -> None:
        """Called when the candidate signals the pipeline is back to normal."""
        if self.chaos_markers is not None:
            self.chaos_markers.recovery_completed_at = at
