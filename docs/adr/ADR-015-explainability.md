# ADR-015: Explainability: Evidence-Grounded Reports and Shapley Attribution

**Status**: Accepted
**Date**: 2026-12-18

## Context

Hiring reviewers read two things that orchid could not explain until now.

- **The narrative report.** An LLM writes `report_markdown` from a summary of the session. Nothing ties its sentences to what happened.
  - A sentence can state a figure the scores do not contain.
  - It can judge the person ("seemed anxious"), mention a protected attribute, or slip into a hiring recommendation.
  - Those last two break CLAUDE.md §10, and both create disparate-treatment risk.
- **The calibrated measure (ADR-012).** θ is a single number on a logit scale. A reviewer cannot see which dimensions pushed it up or down.

Regulation asks for exactly this kind of explanation:
- the EU AI Act treats employment as high-risk, with transparency duties (Annex III);
- Colorado SB 26-189 gives candidates a right to more information about automated decisions;
- NYC LL144 requires bias audits.

RESEARCH.md §4.7 (report bias review) and §3.6 (Shapley values) plan this work. CLAUDE.md §1 still applies: orchid surfaces signals for human reviewers. It does not decide.

### Constraints

- **No candidate text in the writer's evidence.** Prompts and commands can carry secrets, or instructions aimed at the report writer (prompt injection).
- **Fault ids stay private.** The report writer never sees them (an existing invariant).
- **No new mandatory cost.** Every check that decides must be deterministic.
- **Scores do not change.** `SCORING_VERSION` stays 3.0.0.

## Decision

### 1. Evidence catalogue (`services/evaluator/evidence.py`, `evidence-1`)

Each session gets a numbered list of citable facts (`E1`, `E2`, …). Every item has a kind, a one-line label, the `event_id`s behind it, its time on the session clock and numeric facts. The kinds are:

- one item per dimension score;
- session length;
- prompt counts per agent;
- each scripted fault, caught or not and how fast, described by agent and time, never by id;
- corrections of replies that carried no fault;
- each correction;
- the injected chaos fault, and the first action after it;
- verification habits;
- outcome checks;
- phase shares;
- judgements: the style classification and the Shadow Agent's reconstruction lines.

Labels are built only from structured fields. Identifiers taken from events (agent names, error types, check ids, chaos types) are checked against narrow patterns before they are used.

### 2. Grounding check (`services/evaluator/report_grounding.py`, `report-grounding-1`)

The writer receives the catalogue and must end every sentence with the ids it relies on (`… [E5].`). The check splits the report into sentences and applies these rules, in this order:

1. **Forbidden content** is removed even when it is cited:
   - protected attributes (gendered pronouns, age, ethnicity, religion, disability, …);
   - personality or mental-health judgements;
   - hiring recommendations;
   - code-quality judgements.

   The word lists (`loaded-terms-1`) are deliberately narrow, so "race condition", "old offset" and "man page" survive.
2. **Uncited** sentences are removed, as are sentences that cite ids which do not exist.
3. **Figures must come from the cited evidence:** decimals, percentages, m:ss times, and quantities with a time unit.
   - Rounding and unit conversion are tolerated (seconds ↔ minutes, share ↔ percent).
   - A judgement item cannot vouch for a figure.
   - Bare small integers are not checked.

**What happens to removed sentences:** each one is recorded by rule only (`removed[].rule`). Its text is never stored, because it may contain exactly the language the check keeps out of the record.

**Fallback:** if fewer than 3 sentences survive, or more than half were removed, the report is replaced by a deterministic summary. That summary is built from the evidence labels alone (`status: fallback`), and it passes its own check. Either way, the evidence the report cites is appended as an "Evidence" list and stored in `report_grounding.evidence`, so the report can be audited on its own.

**Optional second model:** setting `ORCHID_REPORT_REVIEWER=1` sends each kept sentence and its evidence to a second model, which removes claims the evidence does not support (`not_entailed`).
- It is off by default because it costs one more call per session.
- It goes through `LLMClient`, so it is instrumented (Rule 7) and recorded in cassettes.
- If its reply cannot be parsed, nothing is removed (`reviewer: failed`).

**Prompt changes:** the writer's prompt now asks for "observations for the interviewers to explore" instead of "actionable observations for the hiring team", and it names a style only as a classification. The report call no longer passes `temperature` (the Anthropic client had already been dropping it).

### 3. Shapley attribution of θ (`services/evaluator/mfrm.py`, `shapley-1`)

For a measured session, each dimension's contribution is its exact Shapley value:
- v(S) is the EAP θ computed from only the observations in S;
- v(∅) is the prior mean, 0;
- all 2ⁿ coalitions are enumerated (n ≤ 6).

The contributions add up to θ, dimensions with the same information get the same credit, and raising one dimension's score never lowers its own contribution. Tests check these properties and compare the result against the permutation definition.

Contributions depend on the calibration: a high score on a dimension most candidates score high on contributes little. `SessionMeasure` gains `attribution_version` and `contributions`, which hold the dimension, its observed score band and its logits.

Attribution is computed only for a single session's measurement (`GET /sessions/{id}/measurement`). Bulk measurement (`person_measures`, used by the validity study) skips it, because it costs 2ⁿ EAP evaluations per person and nothing reads it there.

### 4. Dashboard

- **Report.** The session page renders citations as chips with the evidence in a tooltip, a status note (grounded, withheld, or pre-Sprint 19) and the evidence list with session times.
- **Calibrated measure.** A new card shows θ and diverging contribution bars, positive in `#2A64A8` and negative in brand gold. The pair passes the palette validator.
  - The gold falls below 3:1 contrast on white, so every bar also shows its signed value, and a table carries the same data for screen readers.

## Consequences

- **Every sentence a reviewer reads points at session events, or the report says it was withheld.** "Why does it say that?" has an answer, and the Compliance Pack can say so.
- **Reports can get shorter.** A writer that ignores the citation format falls back to the evidence summary. That outcome is safe but terse.
  - Watch the share of `fallback` statuses in production.
  - If it is high, adjust the prompt, not the thresholds.
- **The checks are lexical.** A paraphrase can avoid the word lists ("the candidate's background"), and a cited sentence can still interpret beyond its evidence. The optional reviewer covers the second gap at a cost. Neither replaces human review of samples.
- **Offline re-scoring.** The report prompt changed, so re-scoring a pre-Sprint 19 session replaces the report with the existing notice (`report_grounding: null`). A review the cassette cannot serve is skipped (`reviewer: failed`) rather than re-run.
- **Shapley explains the model, not the person.** Contributions are only as meaningful as the calibration. They are exploratory whenever the calibration is (ADR-012 thresholds), and the card says so.
- **Not done:**
  - event-level attribution inside a dimension ("trust dropped because of these 2 corrections"); the evidence items give the events, but not their weights;
  - Bradley–Terry pairwise judging (§4.3);
  - applying the same grounding check to the candidate report (F7), which is deterministic and needs none today.

### Versioning

- New independent versions: `evidence-1`, `report-grounding-1`, `loaded-terms-1`, `shapley-1`.
- `SCORING_VERSION` stays 3.0.0, and `mfrm-1` is unchanged: θ is computed exactly as before.
- The fingerprint gains an optional `report_grounding`. `SessionMeasure` gains `attribution_version` and `contributions`.

### Testing

- `tests/unit/test_report_grounding.py` covers:
  - catalogue content, and that candidate text, fault ids and unsafe identifiers never enter it;
  - each removal rule, and that ordinary engineering language is kept;
  - fallback thresholds, and that the fallback passes its own check;
  - the reviewer, both when it applies and when its reply cannot be parsed.
- `tests/unit/test_attribution.py` covers:
  - efficiency, symmetry, monotonicity and agreement with the brute-force permutation definition;
  - collapsed categories, and unmeasured sessions.
- `tests/unit/test_fingerprint_assembly.py` covers the end-to-end report: the writer receives the catalogue, and a hiring sentence is removed from an otherwise grounded report.
- **Mutation.** 11 deliberate mutations: 10 were caught, two of them only after tests were added for them; the other changed only an unused variable, so it was equivalent.
