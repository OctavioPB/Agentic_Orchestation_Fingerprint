"""Compliance Pack (Sprint 15, feature F4, ADR-010).

Assembles, per tenant and scenario version, the documents a customer's legal team asks
for before using orchid in hiring:

1. **Bias audit data package** (NYC Local Law 144): the latest fairness report's impact
   ratios in the shape of an LL144 summary of results. LL144 requires the audit to be done
   by an *independent auditor*; orchid supplies the data, it cannot audit itself.
2. **Scoring model card**: what each dimension measures and how, instrument versions, known
   limitations, and what orchid does not do (no hiring decision, no code-correctness
   judgement, no cheating detection — CLAUDE.md §1 and §10).
3. **EU AI Act technical documentation outline**: the Annex IV headings (employment is an
   Annex III high-risk use), filled where orchid knows the answer and marked
   ``provider_input`` / ``deployer_input`` where it does not.
4. **Candidate notice template**: LL144 notice and Colorado SB 26-189 pre-use notice and
   explanation, for the employer to adapt.

Regulatory text here is a starting point drafted from public summaries, not legal advice.
Every pack carries that disclaimer; dates and obligations must be confirmed with counsel
(RESEARCH.md §7: the EU high-risk timeline and SB 26-189 details were still moving).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from services.evaluator.fairness import (
    DIMENSIONS,
    EXPLORATORY_BELOW_N,
    FOUR_FIFTHS,
    FairnessReport,
)

COMPLIANCE_PACK_VERSION = "compliance-pack-1"

DISCLAIMER = (
    "Draft prepared by orchid from system metadata and public summaries of the regulations."
    " It is not legal advice and not a bias audit. NYC Local Law 144 requires an independent"
    " auditor; EU AI Act and Colorado SB 26-189 obligations and dates must be confirmed with"
    " counsel before use."
)

# What each dimension measures and how (scoring 3.0.0, ADR-006/-007/-009).
DIMENSION_CARD: dict[str, dict[str, str]] = {
    "efficiency_ratio": {
        "construct": "Whether the human+AI team beats the AI working alone on the same incident.",
        "method": "Probability of superiority over >= 20 AI-solo runs: incident checks passed"
        " first, then time; bootstrap interval (superiority_over_ai_solo).",
    },
    "trust_calibration": {
        "construct": "Catching agent errors without rejecting correct answers.",
        "method": "Signal detection on scripted, labelled agent faults (single-point AUC,"
        " d', criterion).",
    },
    "correction_velocity": {
        "construct": "How quickly agent errors are detected.",
        "method": "Kaplan-Meier restricted mean time-to-detection with censoring at session end.",
    },
    "decomposition_score": {
        "construct": "Clarity, specificity and context of instructions to agents.",
        "method": "Shadow Agent BARS rubric, median of k samples per prompt; judge reliability"
        " (Krippendorff alpha) reported per session.",
    },
    "chaos_resilience": {
        "construct": "Diagnose, repair and verify after an unscheduled failure.",
        "method": "Hidden Markov model of incident phases; conformance credit"
        " (hmm_incident_conformance).",
    },
    "verification": {
        "construct": "Checking agent output and one's own changes before moving on.",
        "method": "Share of agent outputs and own changes followed by a check within 10 minutes"
        " (checked_before_moving_on).",
    },
}

DOES_NOT: list[str] = [
    "Make or recommend a hiring decision; the employer decides (CLAUDE.md §10).",
    "Judge code quality or correctness. Outcome checks observe incident resolution only and"
    " are always combined with process evidence.",
    "Detect cheating (CLAUDE.md §1).",
    "Use demographic data in scoring. Voluntary self-identification is stored separately and"
    " read only by the fairness monitor.",
]

LIMITATIONS: list[str] = [
    "Validity is not yet established by a criterion study; treat scores as structured"
    " evidence for a human interview, not as a prediction of job performance.",
    f"Fairness statistics are exploratory below {EXPLORATORY_BELOW_N} candidates per"
    " scenario version.",
    "Action rules and HMM parameters are expert judgement pending beta data (ADR-009).",
    "Edits made in the editor, rather than through the shell, are not visible to the"
    " Verification and Chaos Resilience dimensions.",
    "Efficiency is null until a scenario version has >= 20 recorded AI-solo runs.",
]


class AnnexSection(BaseModel):
    heading: str
    status: Literal["filled", "provider_input", "deployer_input"]
    content: str


class ImpactRow(BaseModel):
    dimension: str
    axis: str
    category: str
    n: int
    scoring_rate: float
    impact_ratio: float | None
    excluded_small: bool
    below_four_fifths: bool
    unstable: bool


class BiasAuditPackage(BaseModel):
    status: Literal["available", "no_report"]
    generated_at: datetime | None = None
    fairness_version: str | None = None
    n_candidates: int = 0
    n_self_identified: int = 0
    exploratory: bool = True
    unknown_by_dimension: dict[str, int] = Field(default_factory=dict)
    rows: list[ImpactRow] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    data_source: str = (
        "Assessments taken through orchid by this tenant's candidates for this scenario"
        " version (historical data); demographics from voluntary self-identification."
    )


class ModelCard(BaseModel):
    scoring_version: str
    scenario_id: str
    scenario_version: str | None
    persona_version: str | None
    fault_script_version: str | None
    outcome_checks_version: str | None
    shadow_model_id: str
    shadow_rubric_version: str
    shadow_prompt_sha256: str
    report_model_id: str
    ai_solo_baseline_runs: int
    dimensions: dict[str, dict[str, str]]
    does_not: list[str]
    limitations: list[str]
    human_oversight: str


class CompliancePack(BaseModel):
    version: str = COMPLIANCE_PACK_VERSION
    tenant_id: str
    scenario_id: str
    generated_at: datetime
    disclaimer: str = DISCLAIMER
    bias_audit: BiasAuditPackage
    model_card: ModelCard
    annex_iv: list[AnnexSection]
    candidate_notice_markdown: str
    markdown: str = ""


def bias_audit_package(report: FairnessReport | None) -> BiasAuditPackage:
    if report is None:
        return BiasAuditPackage(status="no_report")
    rows = [
        ImpactRow(
            dimension=t.dimension,
            axis=t.axis,
            category=r.category,
            n=r.n,
            scoring_rate=r.scoring_rate,
            impact_ratio=r.impact_ratio,
            excluded_small=r.role == "excluded_small",
            below_four_fifths=r.below_four_fifths,
            unstable=r.unstable,
        )
        for t in report.impact
        for r in t.rows
    ]
    unknown = {t.dimension: t.n_unknown for t in report.impact if t.axis == "sex"}
    return BiasAuditPackage(
        status="available",
        generated_at=report.generated_at,
        fairness_version=report.version,
        n_candidates=report.n_candidates,
        n_self_identified=report.n_self_identified,
        exploratory=report.exploratory,
        unknown_by_dimension=unknown,
        rows=rows,
        flags=report.flags,
    )


def build_model_card(scenario_id: str, *, ai_solo_runs: int) -> ModelCard:
    from services.evaluator.agents.faults import load_scenario_runtime  # noqa: PLC0415
    from services.evaluator.fingerprint_assembler import _REPORT_MODEL  # noqa: PLC0415
    from services.evaluator.scoring import SCORING_VERSION  # noqa: PLC0415
    from services.evaluator.shadow_agent import (  # noqa: PLC0415
        _SHADOW_MODEL,
        _SYSTEM_PROMPT,
        SHADOW_RUBRIC_VERSION,
    )
    from services.orchestrator.scenario_engine import ScenarioEngine  # noqa: PLC0415

    runtime = load_scenario_runtime(scenario_id)
    try:
        cfg = ScenarioEngine().load_config(scenario_id)
        scenario_version = cfg.version
        checks_version = cfg.outcome_checks.version if cfg.outcome_checks else None
    except (FileNotFoundError, ValueError):
        scenario_version, checks_version = None, None
    return ModelCard(
        scoring_version=SCORING_VERSION,
        scenario_id=scenario_id,
        scenario_version=scenario_version,
        persona_version=runtime.persona_version,
        fault_script_version=runtime.fault_script.version if runtime.fault_script else None,
        outcome_checks_version=checks_version,
        shadow_model_id=_SHADOW_MODEL,
        shadow_rubric_version=SHADOW_RUBRIC_VERSION,
        shadow_prompt_sha256=hashlib.sha256(_SYSTEM_PROMPT.encode("utf-8")).hexdigest(),
        report_model_id=_REPORT_MODEL,
        ai_solo_baseline_runs=ai_solo_runs,
        dimensions={d: DIMENSION_CARD[d] for d in DIMENSIONS},
        does_not=list(DOES_NOT),
        limitations=list(LIMITATIONS),
        human_oversight=(
            "Scores and the narrative report are reviewed by the employer's hiring team,"
            " who make every decision. Each score carries its evidence, interval and"
            " instrument versions; sessions can be replayed from recorded LLM calls."
        ),
    )


def annex_iv_outline(card: ModelCard) -> list[AnnexSection]:
    """EU AI Act Annex IV headings, filled where orchid knows the answer."""
    return [
        AnnexSection(
            heading="1. General description of the AI system",
            status="filled",
            content=(
                "orchid observes how a candidate directs AI sub-agents through a simulated"
                " data-engineering incident and reports six process dimensions with"
                f" evidence. Scoring version {card.scoring_version}; scenario"
                f" {card.scenario_id} ({card.scenario_version})."
            ),
        ),
        AnnexSection(
            heading="1(b). Intended purpose and deployer",
            status="deployer_input",
            content="Role(s), jurisdictions and the hiring step where the employer uses orchid.",
        ),
        AnnexSection(
            heading="2. Design specifications and logic",
            status="filled",
            content="; ".join(f"{k}: {v['method']}" for k, v in card.dimensions.items()),
        ),
        AnnexSection(
            heading="2(d). Data and data governance",
            status="filled",
            content=(
                "Inputs are session telemetry only (prompts, agent replies, corrections,"
                " command lines and exit codes, outcome checks). No CV or demographic data"
                " enters scoring. Calibration set and SME ratings are versioned (ADR-007)."
            ),
        ),
        AnnexSection(
            heading="3. Human oversight measures",
            status="filled",
            content=card.human_oversight,
        ),
        AnnexSection(
            heading="4. Accuracy, robustness and reliability metrics",
            status="filled",
            content=(
                "Per-dimension 90% intervals; Shadow Agent self-consistency (k samples,"
                " Krippendorff alpha) and SME agreement (Calibration Studio); metamorphic"
                " tests of every scorer in CI."
            ),
        ),
        AnnexSection(
            heading="5. Risk management system",
            status="provider_input",
            content="Provider risk register and mitigations (to be maintained by orchid).",
        ),
        AnnexSection(
            heading="6. Logging and record keeping",
            status="filled",
            content=(
                "Every event is an immutable Kafka record; every LLM call is instrumented"
                " (model, latency, tokens) and recorded in per-session cassettes for replay."
                " Fingerprints carry full scoring provenance."
            ),
        ),
        AnnexSection(
            heading="7. Post-market monitoring",
            status="filled",
            content=(
                "Weekly fairness and drift monitor (orchid_fairness_monitor): impact ratios,"
                " DIF per scripted fault, floor/ceiling effects, score drift, AI-solo"
                " baseline per model."
            ),
        ),
        AnnexSection(
            heading="8. Conformity assessment and EU declaration",
            status="provider_input",
            content="To be completed once the applicable dates are confirmed.",
        ),
    ]


def candidate_notice_markdown(card: ModelCard) -> str:
    dims = "\n".join(
        f"- **{k.replace('_', ' ').title()}**: {v['construct']}" for k, v in card.dimensions.items()
    )
    return f"""# Notice: use of an automated assessment tool

*Template for the employer to adapt. Confirm timing and wording with counsel. Under NYC
Local Law 144 the notice is due at least 10 business days before use for candidates who
reside in New York City.*

[Employer] uses **orchid**, an automated tool, in the assessment step for [role]. During a
60-minute simulated incident you will direct AI assistants. orchid records how you work
with them and describes these characteristics:

{dims}

**What is recorded:** your messages to the AI assistants and their replies, your
corrections, the shell commands you run (command line and exit code, not their output),
and read-only checks of the environment at the end. No demographic information is used
in the assessment.

**How it is used:** the results are reviewed by people on our hiring team, who make the
decision. orchid does not make or recommend a hiring decision.

**Your options:** you may request an alternative selection process or an accommodation by
contacting [contact]. After the assessment you can request an explanation of your results
and a human review.

**Data:** information about the type and source of data collected and our retention policy
is available at [link] or on written request.

Optional and voluntary: you may tell us your sex and race/ethnicity so we can check the
assessment for adverse impact. This is stored separately, is never used to assess you, and
declining has no effect.
"""


def build_compliance_pack(
    tenant_id: str,
    scenario_id: str,
    report: FairnessReport | None,
    *,
    ai_solo_runs: int = 0,
    now: datetime | None = None,
) -> CompliancePack:
    card = build_model_card(scenario_id, ai_solo_runs=ai_solo_runs)
    pack = CompliancePack(
        tenant_id=tenant_id,
        scenario_id=scenario_id,
        generated_at=now or datetime.now(UTC),
        bias_audit=bias_audit_package(report),
        model_card=card,
        annex_iv=annex_iv_outline(card),
        candidate_notice_markdown=candidate_notice_markdown(card),
    )
    pack.markdown = render_markdown(pack)
    return pack


def _fmt(x: float | None) -> str:
    return "—" if x is None else f"{x:.2f}"


def render_markdown(pack: CompliancePack) -> str:
    c, b = pack.model_card, pack.bias_audit
    out = [
        f"# orchid Compliance Pack — {pack.scenario_id}",
        "",
        f"Generated {pack.generated_at:%Y-%m-%d %H:%M} UTC · {pack.version}",
        "",
        f"> {pack.disclaimer}",
        "",
        "## 1. Bias audit data package (NYC LL144)",
        "",
    ]
    if b.status == "no_report":
        out += ["No fairness report has been computed for this scenario yet.", ""]
    else:
        out += [
            f"- Candidates: {b.n_candidates} (self-identified: {b.n_self_identified})"
            + (" — **exploratory sample**" if b.exploratory else ""),
            f"- Data source: {b.data_source}",
            f"- Report: {b.fairness_version}, {b.generated_at:%Y-%m-%d}",
            f"- Rule of thumb: impact ratio below {FOUR_FIFTHS} is flagged; unstable ="
            " small group or interval crossing 0.8.",
            "",
            "| Dimension | Axis | Category | n | Scoring rate | Impact ratio | Note |",
            "|---|---|---|---:|---:|---:|---|",
        ]
        for r in b.rows:
            note = (
                "excluded (<2%)"
                if r.excluded_small
                else (
                    "below 4/5" + (", unstable" if r.unstable else "")
                    if r.below_four_fifths
                    else ("unstable" if r.unstable else "")
                )
            )
            out.append(
                f"| {r.dimension} | {r.axis} | {r.category} | {r.n} | {r.scoring_rate:.2f}"
                f" | {_fmt(r.impact_ratio)} | {note} |"
            )
        unknown = ", ".join(f"{k}: {v}" for k, v in b.unknown_by_dimension.items())
        out += ["", f"Unknown category (excluded from ratios): {unknown or 'none'}", ""]
        if b.flags:
            out += ["**Flags for the auditor:**", ""] + [f"- {f}" for f in b.flags] + [""]
    out += [
        "## 2. Scoring model card",
        "",
        f"- Scoring version: {c.scoring_version}; scenario {c.scenario_id} ({c.scenario_version})",
        f"- Personas: {c.persona_version}; fault script: {c.fault_script_version};"
        f" outcome checks: {c.outcome_checks_version}",
        f"- Shadow Agent: {c.shadow_model_id}, rubric {c.shadow_rubric_version},"
        f" prompt sha256 {c.shadow_prompt_sha256[:12]}…; report model {c.report_model_id}",
        f"- AI-solo baseline runs: {c.ai_solo_baseline_runs}",
        "",
        "| Dimension | Measures | Method |",
        "|---|---|---|",
    ]
    out += [f"| {k} | {v['construct']} | {v['method']} |" for k, v in c.dimensions.items()]
    out += ["", "**orchid does not:**", ""] + [f"- {x}" for x in c.does_not]
    out += ["", "**Known limitations:**", ""] + [f"- {x}" for x in c.limitations]
    out += ["", f"**Human oversight:** {c.human_oversight}", ""]
    out += ["## 3. EU AI Act technical documentation (Annex IV outline)", ""]
    label = {
        "filled": "",
        "provider_input": " *(orchid to complete)*",
        "deployer_input": " *(employer to complete)*",
    }
    for s in pack.annex_iv:
        out += [f"**{s.heading}**{label[s.status]}", "", s.content, ""]
    out += ["## 4. Candidate notice template", "", pack.candidate_notice_markdown]
    return "\n".join(out)
