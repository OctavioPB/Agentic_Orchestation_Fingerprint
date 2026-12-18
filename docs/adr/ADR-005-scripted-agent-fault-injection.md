# ADR-005: Scripted, Labelled Agent Fault Injection

**Status**: Accepted
**Date**: 2026-12-14

## Context

Three of orchid's five dimensions (Trust Calibration, Correction Velocity and, indirectly, Decomposition) depend on how the candidate handles *sub-agent errors*. In scenario v1 those errors are not controlled. DELTA's persona prompt asks it to "occasionally" hallucinate identifiers, and the sub-agents run at `temperature=0.7`. As a result:

1. **No ground truth.** No telemetry event records which agent responses were wrong. The scorer cannot tell a correct catch (hit) from a correction of a correct response (false alarm), so `trust_calibration` gives full marks to a candidate who "corrects" everything.
2. **No measurement invariance.** Two candidates on the same scenario version face different errors, at different times, or none at all. That contradicts the standardisation claim the product makes to customers (Business.md §11.3).
3. **Confounding.** In `corrupted_warehouse`, DELTA's documented hallucination (`event_payload` vs `payload`) is identical to a bug already planted in the workspace (`pipeline.py`, BUG 4), so one candidate action provides evidence for two different things.

This is the prerequisite for the Sprint 12 scoring work (signal detection theory, survival analysis), described in `planning/RESEARCH.md` §3–4.

## Decision

From **scenario v2**, each scenario version ships a locked **fault script** (`agent_fault_script` in its config). The API applies it deterministically to sub-agent responses and labels every affected response in telemetry.

- **Mechanism, `substitute_identifier`:** when the target agent's response mentions a real identifier *inside a code span*, that identifier is replaced with a plausible wrong one. The answer still responds naturally to whatever the candidate asked; only the identifier is wrong. Prose is never modified.
- **Labels:** `AGENT_RESPONSE` gains three optional fields: `injected_fault_id`, `fault_type`, `fault_script_version`. All are nullable with `default: null`, which is BACKWARD-compatible under ADR-004. The candidate-facing WebSocket message never carries them.
- **Rules:** each fault fires at most once per session; at most one fault per response; faults are tried in script order and gated by `min_agent_turn`; one injector per session, shared by all agents. The mutated text is what enters the agent's history, so the conversation stays consistent with what the candidate saw.
- **Undelivered faults:** a fault whose target never appears in a code span is never delivered. Scoring must use only *delivered* faults (recorded in `provenance.delivered_fault_ids`) as its denominator.
- **Persona v2:** DELTA's v2 prompt no longer instructs spontaneous hallucination. Instead it asks DELTA to put identifiers in backticks, which is also what makes faults deliverable. NOVA and ECHO v2 are byte-identical to v1.
- **Sampling:** v2 sub-agents run at `temperature=0.2`, configured per scenario version.
- **Score provenance:** every fingerprint now records `scoring_version`, build SHA, Shadow Agent model ID and system-prompt SHA-256, report model, scenario version, fault-script version and delivered fault IDs.

v1 scenarios are untouched: v1 personas, temperature 0.7, no faults. v1 sessions stay comparable with everything recorded before.

## Relationship to the Hard Rules (CLAUDE.md §7)

- **Rule 3 (chaos injection is Airflow's job):** a fault script is **not** chaos. Chaos is an infrastructure failure injected *during* the session, at a time Airflow decides. A fault script is a locked property of the scenario version, of the same kind as the dirty database seed. Both are planted defects fixed before the session starts. Agent faults can only be applied in the hot path of the agent reply, which Airflow cannot reach. Airflow still owns *which* scenario version a session gets, and `ScenarioEngine` validates the fault script at provision time, so a malformed script fails in the DAG before any candidate starts.
- **Rule 5 (personas are stable):** satisfied by creating `data/scenarios/agents/v2/` and new v2 scenario configs. Nothing under v1 was edited.
- **Rule 2 (Shadow Agent is read-only)** and **§4.4 (Shadow Agent never sees code):** unchanged. The Shadow Agent and the embedding ETL read only `PROMPT_SENT` and `CORRECTION_ISSUED` fields, so labels cannot bias them.

## Consequences

**Enables:**
- Hit / miss / false-alarm classification of every correction, i.e. signal-detection scoring (d′, criterion c) in Sprint 12.
- Time-to-detection with right-censoring for faults that were delivered but never caught.
- Genuine measurement invariance: every candidate on a v2 scenario faces the same evaluated errors.
- Audit trail: any fingerprint can be traced to the exact instrument versions that produced it.

**Forecloses / costs:**
- **Delivery depends on conversation.** A candidate who never asks DELTA about a target identifier never receives that fault. This is measurable (delivered vs. scripted) and is the price of natural conversations. Sprint 12 must report the delivery rate per fault, and a fault that is rarely delivered should be redesigned.
- **Propagation is unlabelled.** After a fault fires, DELTA may repeat the wrong identifier in later turns, because it is in its history. Those echoes are not labelled. Sprint 12 must decide whether to attribute corrections of echoes to the original `fault_id`.
- **Unlabelled ≠ clean.** LLMs can still be spontaneously wrong at temperature 0.2. A response without a label is *unverified*, not *verified correct*. False-alarm rates in Sprint 12 must account for this, for example by offline verification of a sample.
- **v2 has no AI-solo baseline yet.** `efficiency_ratio` returns its neutral fallback for v2 until a real AI-solo run of each v2 scenario is recorded (Rule 4 forbids reusing the v1 baseline). For this reason v2 scenarios are not yet listed in the public `GET /scenarios` catalogue.
