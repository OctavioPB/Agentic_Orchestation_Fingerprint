# ADR-010: Compliance, Fairness Monitoring and LLM Record/Replay

**Status**: Accepted
**Date**: 2026-12-17

## Context

Customers' legal teams ask three things before using orchid in hiring:

1. **Is it biased?** NYC Local Law 144 requires an annual independent bias audit of an automated employment decision tool, with impact ratios by sex, race/ethnicity and their intersection. orchid had no demographic data path and no fairness statistics.
2. **What exactly is it?** The EU AI Act lists employment as a high-risk use (Annex III), which requires technical documentation (Annex IV). Colorado SB 26-189 adds a pre-use notice and an explanation mechanism. orchid had no model card and no candidate-facing output.
3. **Can you reproduce a result?** Re-scoring a historical session re-called the Shadow Agent, which adds judge noise and cost. Nothing recorded what the sub-agents actually returned to a candidate.

### Constraints

- **CLAUDE.md §10:** orchid never makes or recommends a hiring decision.
- **CLAUDE.md §1:** orchid is not a cheating-detection tool.
- **Rule 4:** evaluation is process-only. Demographics must never enter scoring.
- **Rule 7:** every LLM call is instrumented. **All LLM calls go through `LLMClient`.**
- **Sample size:** the fairness statistics (4/5 rule, DIF) are unstable at beta volumes (RESEARCH.md §10).

## Decision

### 1. Voluntary self-identification, isolated from scoring

- **Storage.** A new table, `candidate_self_id(tenant_id, candidate_id, sex, race_ethnicity)`.
  - Sex categories: `female`, `male`, `another`.
  - Race/ethnicity: the EEO-1 categories used in LL144 audits.
  - `decline` is always allowed, and it is the default.
- **Write-only API.** `PUT /candidates/{id}/self-identification` stores the answers. No endpoint returns one candidate's answers; they leave the database only as aggregate statistics.
- **Isolation.** Self-identification is read in exactly one place: `services/api/compliance_repository.py`, which builds audit records for the fairness report. A test fails if any scoring module mentions demographics.
- **Purge.** The candidate purge deletes it.

### 2. Fairness and drift statistics (`services/evaluator/fairness.py`, `fairness-1`)

The functions are pure and work on each candidate's latest fingerprint for a scenario version.

- **Impact ratios, LL144 style.** orchid's scores are continuous, so the LL144 *scoring rate* applies: the share of a category scoring strictly above the full-sample median.
  - Impact ratio = the category's scoring rate ÷ the highest category's scoring rate.
  - Computed per dimension, for sex, race/ethnicity and intersectional categories.
  - Unknown/declined candidates are excluded from the ratios and counted.
  - Categories under 2% of the sample are listed but excluded from the ratios.
- **Honest uncertainty.** Each ratio carries:
  - a 90% Katz log interval;
  - a two-sided Fisher exact p-value against the reference category;
  - an `unstable` mark when either group has fewer than 30 people or the interval crosses 0.8.
- **DIF.** Mantel–Haenszel differential item functioning for each scripted fault, per axis, comparing each group with the largest group.
  - Matching is on the rest score (other faults caught).
  - Results get ETS A/B/C classes. The classes are simplified: the operational rule also tests whether |Δ| > 1 itself.
  - A DIF flag points at a fault to fix in the scenario, not at a candidate.
  - To support DIF, the fingerprint gained `fault_outcomes`: for each delivered fault, the fault id, whether it was caught, and the time to catch. It never contains the mutation.
- **Distribution and drift.**
  - Floor/ceiling shares per dimension, flagged above 15%.
  - The standardized mean difference between the last 30 days and earlier, flagged above 0.5 when both windows hold at least 30 sessions.
  - The share of sessions in each Shadow judge-reliability band.
  - AI-solo baseline runs per model and prompt version.
- **Exploratory below 200 candidates.** The report says so in its first note.
- **Pure-Python implementation.** The statistics (Fisher, Katz, MH, χ²) are implemented in pure Python, as the rest of scoring is. They are pinned by:
  - textbook values;
  - symmetry and relabelling invariance;
  - simulated DIF and no-DIF populations;
  - three mutation tests, all caught.

### 3. Fairness monitor DAG

`orchid_fairness_monitor` runs weekly. For every (tenant, scenario) pair that has fingerprints, it stores a report in `fairness_reports`. `POST /compliance/fairness/{scenario_id}/run` computes one on demand. The DAG never changes a score.

### 4. Compliance Pack (F4, `services/evaluator/compliance.py`)

`GET /compliance/pack/{scenario_id}` returns JSON or Markdown, and the dashboard shows it on `/compliance`. It has four sections:

1. **Bias audit data package.** The latest report in the shape of an LL144 summary of results: counts, scoring rates, impact ratios, unknowns and flags.
2. **Scoring model card.**
   - Construct and method per dimension.
   - All instrument versions.
   - What orchid does not do: no hiring decision, no code-correctness judgement, no cheating detection, no demographics in scoring.
   - Known limitations.
   - Human oversight.
3. **EU AI Act Annex IV outline.** Every section is marked `filled`, `provider_input` (orchid to complete) or `deployer_input` (the employer to complete).
4. **Candidate notice template.** It covers:
   - LL144 elements: 10 business days, the characteristics assessed, the alternative process or accommodation, and data retention on request;
   - the Colorado pre-use notice and explanation;
   - the voluntary self-ID request.

Every pack starts with a disclaimer. It is a draft from system metadata and public summaries, not legal advice and not an audit. LL144 requires an independent auditor, and dates and obligations must be confirmed with counsel.

### 5. Candidate development report (F7, `services/evaluator/candidate_report.py`)

`GET /sessions/{id}/candidate-report` returns the report; the dashboard shows it at `/sessions/{id}/candidate-report`, which is printable. The employer releases it.

- **Deterministic, no LLM.** Each observation is derived from `score_details` and the strategy map.
- **Six dimensions.** For each one, the report gives what it measures, a band (Strength ≥ 0.7, Focus area < 0.4, On track in between, or Not enough evidence), an observation and one suggestion.
- **It never contains:**
  - scores, percentiles or comparisons;
  - a hiring signal;
  - fault ids, injected identifiers or fault counts (proportions are given in words);
  - outcome-check commands;
  - the hiring-manager narrative.

  Leaving these out lets the report be shared without giving away the scenario. A test checks every one of them.
- **About section.** It explains which data was used and how to request a human review or an alternative process.

### 6. LLM record/replay (`services/evaluator/agents/cassette.py`, RESEARCH.md 5.2)

- **The wrappers.** `RecordingLLMClient` and `ReplayLLMClient` both implement `LLMClient`, so business code does not change.
  - Recording is transparent and never fails a call.
  - Replay serves identical requests (a SHA-256 over messages, model, max tokens and temperature) first-in first-out.
  - Replay is strict by default: a miss raises `CassetteMissError` and no model is called.
- **What is recorded.**
  - Sub-agent calls, in the API (`ORCHID_RECORD_CASSETTES`, on by default; one channel per agent).
  - Shadow Agent and report calls, in the assembly DAG (channel `scoring`).
  - Storage is one JSON-lines file per session and channel under `ORCHID_CASSETTE_DIR` (default `data/cassettes/`, gitignored).
- **Audit replay.** Replaying a session's cassette through a fresh `SubAgent` and `FaultInjector` reproduces the delivered replies, including the injected faults. This is tested.
- **Re-scoring.** `python -m services.evaluator.rescore SESSION.json [--old FP.json]` runs current scoring with the recorded judge outputs and prints the score changes.
  - A changed Shadow request is a miss, not a silent new call.
  - `--live-fallback` must be passed explicitly to allow new calls.
- **Cassettes are personal data.** They hold candidate prompts, and the candidate purge deletes them.

## Consequences

**Enables**

- **A credible answer to the buyer's first objection.** The bias-audit data, model card, Annex IV outline and notice exist and are generated from live data and versions.
- **DIF turns fairness into scenario engineering.** A fault that is harder for one group at equal skill can be rewritten.
- **The candidate gets actionable feedback** and a route to human review. This fits the right-to-explanation expectations and the PLG channel (F7).
- **Scoring changes become measurable** on historical sessions without judge noise or cost. Audits can reproduce what the candidate saw.

**Forecloses / costs**

- **The statistics are exploratory for a long time.** With a few dozen candidates per scenario, almost every ratio is `unstable` and DIF is `insufficient_sample`. The report says so; it must not be presented as a passed audit.
- **Self-ID only helps if collected.** The employer has to ask candidates (the notice template includes the request), and response rates will shape the "unknown" count.
- **Regulatory text is drafted from summaries.** EU high-risk dates (Digital Omnibus) and SB 26-189 details must be confirmed in the official texts and with counsel before customer use.
- **Cassettes add storage and retention duties.** They are files on the API host, not object storage. A multi-instance deployment needs a shared store, and the Kafka layer still has no retention DAG.
- **The Airflow container cannot yet run these DAGs.** The compose Airflow mounts only `dags/`, not `services/`. This was known since the AI-solo pilot.
- **Re-scoring needs Qdrant for style matching.** Offline, the style comes from the Shadow Agent.

### Versioning

- `SCORING_VERSION` stays **3.0.0**: no score changes meaning.
- New, independent versions: `fairness-1`, `compliance-pack-1`, `candidate-report-1`, `cassette-1`.
- The fingerprint schema gained an optional `fault_outcomes` field. It is empty for fingerprints assembled before Sprint 15.

## Amendment: pre-merge code review (Sprint 18)

- **Re-scoring after a scoring change.** The narrative report prompt embeds the scores. Any scoring change therefore missed the report's recording and aborted the re-score.
  - Now a miss on the report request is answered with a fixed notice (`REPORT_NOT_REGENERATED`) and `report_regenerated=false`, and the scores are still compared.
  - A Shadow Agent miss still stops the run. Before the fix, `ShadowAgent.sample` caught it as a failed sample and silently scored on fewer samples; it now re-raises `CassetteMissError`.
- **Tenant purge.** `DELETE /admin/tenants/{id}/data` now deletes each session's cassettes, as the candidate purge already did. Cassettes hold candidate prompts.
- **Comparable scores only.** The fairness report uses only fingerprints scored under the current major `SCORING_VERSION` (`services/evaluator/comparability.py`). Fingerprints without provenance (pre-Sprint 11) are excluded, and the exclusion count is logged.
  - Before the fix, the report mixed 2.x and 3.x scores, so a formula change could read as a group difference.
