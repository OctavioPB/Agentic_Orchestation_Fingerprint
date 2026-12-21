# ADR-008: Evidence-Centered Design as orchid's Assessment Architecture

**Status**: Accepted
**Date**: 2026-12-14

## Context

orchid makes claims about people ("this candidate calibrates trust in AI output well") from behaviour in a simulation. Enterprise buyers, I-O psychologists and regulators expect such claims to be traceable, as do the EU AI Act Annex III and Colorado's ADMT rules. Each claim should trace back to the observable evidence behind it and to the task features that elicited that evidence.

Until now orchid's design lived in code and in CLAUDE.md, not in the vocabulary assessment professionals use.

Evidence-Centered Design (ECD) is the standard framework for simulation-based assessment (Mislevy, Steinberg & Almond, 2003). ETS developed it, and Cisco NetPass and Shute's stealth assessments used it. ECD separates three models:
- **Competency:** what we claim about the person.
- **Evidence:** which observations support those claims, and how.
- **Task:** which situations produce those observations.

## Decision

orchid adopts ECD as its formal assessment architecture. This ADR is the reference mapping. Any new dimension, scoring rule or scenario must state where it sits in the three models below before it is built.

### 1. Competency model: what orchid claims

One overarching construct: **orchestration of AI agents under realistic engineering conditions**. It is observed through five dimensions plus a descriptive style. orchid makes no claim about code correctness or hire/no-hire (CLAUDE.md §10).

| Competency variable | Claim when high | Scale |
|---|---|---|
| Efficiency | The human–AI team resolved the incident faster than AI alone | [0, 1], relative to the same scenario version's AI-solo baseline (Rule 4) |
| Trust calibration | Catches real agent errors without questioning correct output | [0, 1] discernment (AUC); tendency b ∈ [−1, 1] |
| Correction velocity | Agent errors are caught quickly; none are left to propagate | [0, 1] = 1 − RMST/600 s |
| Decomposition | Instructions to agents are clear, scoped and context-rich | [0, 1] = mean of the prompt medians (0–10) ÷ 10 |
| Chaos resilience | Responds promptly and actively to an infrastructure failure | [0, 1] |
| Orchestration style (descriptive) | architect / executor / debugger / delegator | Nominal; never scored |

### 2. Evidence model: from events to claims

ECD splits this into **evidence identification** (work product → observables) and **evidence accumulation** (observables → competency estimate with uncertainty).

**Work products.** The 8 Kafka telemetry events of a session (`docs/schema/*.avsc`): `SCENARIO_STARTED`, `PROMPT_SENT`, `AGENT_RESPONSE`, `CORRECTION_ISSUED`, `CODE_EXECUTED`, `FOCUS_SHIFT`, `CHAOS_INJECTED`, `SCENARIO_ENDED`.

| Competency | Evidence identification (observables) | Evidence accumulation (statistical model) | Code |
|---|---|---|---|
| Efficiency | Session duration (start → end) | Ratio to the AI-solo duration of the same scenario version; no interval (single baseline run) | `scoring.efficiency_ratio` |
| Trust calibration | Per delivered fault: hit or miss, including echoes. Per unlabelled response: false alarm or correct rejection (style corrections excluded) | Signal detection: single-point AUC; bias b; d′ and c as diagnostics; stratified bootstrap | `scoring.trust_calibration`, ADR-006 |
| Correction velocity | Per fault: time from delivery to first correction, right-censored at session end | Kaplan–Meier RMST at τ = 600 s; bootstrap over faults | `scoring.correction_velocity`, ADR-006 |
| Decomposition | Per `PROMPT_SENT`: clarity, specificity and context richness, 0–10, rated by the Shadow Agent against the BARS rubric | Median of k judge samples per prompt; mean over prompts; two-level bootstrap. Rater reliability via Krippendorff's α | `shadow_agent`, `scoring.decomposition_score`, ADR-007 |
| Chaos resilience | Latency of the first action after `CHAOS_INJECTED`; count of actions in the window | Mean of a speed term and a thoroughness term; no interval (single event). To be replaced by process mining (Sprint 14) | `scoring.chaos_resilience` |
| Style | Prompt embeddings (centroid) and the Shadow Agent's vote | Nearest benchmark centroid; Shadow majority vote as fallback | `style_classifier`, `shadow_agent` |

**Rules of the evidence model:**
1. **Unknown is not average.** When no observable exists for a competency, the result is `insufficient_evidence`, never an imputed value (ADR-006).
2. **Every estimate carries its uncertainty** (90% interval), or states why it cannot.
3. **Ground truth comes from the task, not from inference.** Fault labels are written into the scenario's fault script (ADR-005). They are never inferred from candidate behaviour, and never shown to the candidate or to the report writer.
4. **Human-judged observables have measured reliability.** That means self-consistency per session and agreement with SMEs on the calibration set (ADR-007).
5. **Read-only observation.** The evidence model never alters the task while it runs (Rule 2).

### 3. Task model: which situations elicit the evidence

| Task feature | Evidence it elicits | Where it is defined | Invariant |
|---|---|---|---|
| Broken environment with planted data-quality and pipeline defects | Decomposition (the candidate must brief agents on concrete defects), efficiency | `data/scenarios/<version>/` seeds and brief | Fixed per scenario version |
| Three sub-agents with stable personas (DELTA, NOVA, ECHO) | Delegation and decomposition across roles; style | `data/scenarios/agents/<version>/` | Rule 5: persona changes need a new scenario version |
| Scripted agent faults (v2+) | Trust calibration (signal), correction velocity | `configs/*.json → agent_fault_script` | Same faults, same triggers for every candidate (ADR-005) |
| Unflagged agent responses | Trust calibration (noise: false alarms) | Emerge from the persona at low temperature | Not verified correct; F is an upper bound |
| Chaos event at a fixed time | Chaos resilience | Scenario config, injected by Airflow | Rule 3: chaos is Airflow's job |
| Fixed duration (60 min) | Comparable session lengths; censoring horizon | Scenario config | Changing it changes the instrument |
| AI-solo baseline run | Reference for efficiency | `ai_solo_baseline_path` per scenario version | Rule 4: never reused across versions |

A **scenario version** is the unit of standardisation: competency estimates are comparable only within one scenario version and one scoring version. Provenance records both.

## Consequences

**Enables:**
- A single reference a customer's I-O psychologist or auditor can follow from claim → evidence → task. It feeds directly into the Compliance Pack (F4, Sprint 15) and the Annex III technical documentation.
- A checklist for change review. A new dimension (e.g. Verification, F1) must name its observables, accumulation model, eliciting task features and invariant before implementation.
- It makes the known gaps explicit:
  - Chaos resilience still uses a count-based accumulation model.
  - Efficiency is not yet conditioned on outcome.
  - No dimension yet has criterion-validity evidence (Business.md §11.4).

**Costs / risks:**
- Documentation only, so it can drift from the code. Mitigation: every row names its code location, and ADRs that change scoring must update this mapping.
- ECD vocabulary does not by itself make the instrument valid. Validity still requires the criterion study planned with beta data.
