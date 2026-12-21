# ADR-014: Automatic Generation of Scenario Variants (AIG)

**Status**: Accepted
**Date**: 2026-12-18

## Context

orchid has two scenarios, and every candidate who takes "The Corrupted Warehouse" sees the same tables, the same column names and the same agent mistakes at the same moments. Three problems follow:

- **Exposure.** Once one candidate shares the scenario, the next can arrive knowing that `signup_date` is the column DELTA will get wrong. Rotating pools of items improves test security (Sommer & Arendasy, 2025).
- **Reliability.** Business.md §11.3 calls for parallel-forms reliability. That needs forms of known, equal difficulty.
- **Coverage.** Hand-authoring a scenario costs days. The cost of a larger library grows linearly with its size.

RESEARCH.md §4.6 / F9 plans automatic item generation (AIG). Under that plan, scenarios become templates with surface variables and difficulty variables ("radicals"), and generated variants are calibrated on the S16 scale.

### Constraints

- **Rule 5.** A scenario version never changes once published, and personas are versioned separately.
- **Rule 4.** `efficiency_ratio` needs AI-solo runs of the same scenario version.
- **Rule 3.** Chaos stays Airflow's job: a variant only changes *when* the existing fault lands.
- **ADR-005.** Agent mistakes are scripted and labelled. A variant must keep each mistake meaningful: a hallucinated name that turns out to exist is no longer a mistake.
- **No surprise costs.** Generation must be useful without calling an LLM.

## Decision

### 1. Templates (`data/scenarios/templates/<id>.json`)

A template points at a published parent scenario and its workspace, and declares:

- **Identifiers.** The tables and columns that can be renamed. Kafka message fields (`payload`, `event_id`, …) are deliberately left out, because the pipeline reads them from the telemetry envelope.
- **Domain packs (surface variables).** A full rename map per business domain. The first template ships four packs: retail (the parent), logistics, streaming and hospitality.
- **Radicals (difficulty variables):**
  - chaos trigger time: 20, 30 or 40 min;
  - which scripted faults are active: all three, or two of them;
  - a shift of each fault's trigger by +0 or +2 agent turns.

### 2. Deterministic generation (`services/orchestrator/aig.py`, `aig-1`)

No LLM writes scenario content. Generation is a deterministic rewrite:

- **Renaming.** Whole-identifier and case-sensitive. It applies to every text file of the workspace (seed, pipeline, README), the description, the outcome-check commands and the fault descriptions.
- **Scripted mistakes are replayed, not copied.** The generator infers the kind of mistake each fault makes and makes the same kind of mistake on the renamed identifier:
  - word swap: `raw_events → events_raw` becomes `raw_signals → signals_raw`;
  - suffix swap: `signup_date → signup_at` becomes `onboard_date → onboard_at`;
  - case folding: `unit_Price → unit_price` becomes `unit_Weight → unit_weight`.

  Fault ids are unchanged, so S15's DIF-by-fault works across variants. Fault-script and outcome-check versions get a `+aig.<key>` suffix.
- **Identity.** The `scenario_id` is `<parent>_aig_<sha256(spec)[:8]>`. The config records the template, spec, renames and a content hash. Personas, sub-agent temperature and session length are inherited unchanged.
- **Publication.** `generate --write` writes:
  - `data/scenarios/aig/configs/`, which the scenario engine, fault runtime and outcome-check loaders already glob;
  - `services/sandbox/variants/<id>/`, which the sandbox image copies and the entrypoint activates by `SCENARIO_ID`;
  - a QA report in `data/scenarios/aig/qa/`.

  Re-publishing identical content is a no-op; different content under the same id raises.

### 3. Multi-stage QA (`services/orchestrator/aig_qa.py`)

These checks block publication:

- **Identifiers.** Valid SQL identifiers, not keywords, no duplicates, no collisions with kept names.
- **Residue.** No original identifier left in the files or the config.
- **Faults.**
  - the mistake can be made on the new name;
  - the target exists;
  - the hallucination does not exist. Case-folded mistakes are exempt from this last check by design.
- **Timing.** The chaos fault lands no earlier than 10 min after the start and no later than 10 min before the end.
- **Fault coverage.** At least one known fault stays active.
- **Compiles.** Every Python file compiles.
- **Seed dry run.** The seed runs in a scratch directory and creates exactly the renamed tables.
- **Sensitive terms.** No protected-characteristic or loaded terms that the parent does not already have. Identifiers are split into words before matching.

Gendered pronouns raise a warning only. The parent README calls DELTA "his", so every variant inherits that warning. Fixing it means a new parent version.

**Optional LLM reviewer.** `LLMVariantReviewer` reads the candidate-facing text through the instrumented `LLMClient` (rule 7), with the Shadow model by default and no `temperature` sent. Its notes are advisory and never block. It is opt-in because it costs money.

### 4. Calibration: parallel forms and LLTM (`services/evaluator/difficulty.py`, `lltm-1`)

Each variant is its own element of the MFRM scenario facet. The weekly psychometric calibration now adds one `FormsReport` per template to the psychometric report:

- **Parallel forms (TOST).**
  - `parallel` when the 90% CI of δ_variant − δ_parent lies within ±0.3 logits;
  - `different` when the 95% CI excludes 0 and the gap exceeds the margin;
  - otherwise `undetermined`.
- **LLTM (Fischer, 1973), two-step form.** A WLS regression of the variants' δ on their radicals and domain-pack dummies, weighted by 1/SE².
  - SEs are inflated by residual over-dispersion when Q > df.
  - Radicals that never vary are dropped.
  - Confounded designs are reported as singular.
  - The model needs p + 3 calibrated scenarios.
  - It predicts the difficulty of variants nobody has taken yet.
  - **Surface invariance is tested, not assumed.** A domain pack whose effect exceeds 0.3 logits with a 95% CI excluding 0 is flagged.

The dashboard `/measurement` page shows both.

### 5. Not done

- **Assignment.** *(Resolved by ADR-022.)* No automatic assignment of variants to candidates yet: a client still chooses the scenario id. A rotation policy needs at least two calibrated parallel forms, and it decides what candidates see, so it gets its own decision.
- **Second template.** No template for Silent Pipeline yet. Its workspace, an Airflow DAG plus Qdrant, needs renaming rules for Python symbols, not just SQL identifiers.

## Consequences

**Enables**

- Every template spec produces a feasible variant that passes QA: all 72 combinations of the first template, as the tests show. Exposure of one form no longer exposes the scenario.
- Variant difficulty is measured on the same scale as everything else. The LLTM turns the radicals into a difficulty dial, and parallel forms become a statistical claim rather than an authoring intention.
- The same QA pipeline gates any future template, whether hand-written or LLM-drafted.

**Costs / forecloses**

- **AI-solo baseline.** Each published variant needs its own AI-solo baseline (≥ 20 runs) before `efficiency_ratio` is scored. Until then it is `null`, as for any scenario without runs. Publishing many variants multiplies that cost, so publish few.
- **Calibration data.** Variants spread candidates across more scenario elements: each needs data before it is calibrated. Variants are only linked to the parent's scale if some candidates take both (the `common_persons` design), or if the client accepts the `equivalent_groups` assumption.
- **Sandbox image.** It grows by one small workspace per variant, and must be rebuilt after publishing.
- **Vocabulary limits.** Surface renaming cannot remove knowledge tied to the scenario's structure, such as "the pipeline has six bugs". Exposure resistance is partial.

## Validation

**Generation and QA** (`tests/unit/test_aig.py`, 30 tests):
- the transforms;
- determinism;
- the parent spec reproduces the parent exactly;
- the logistics variant is rewritten consistently;
- all 72 specs pass QA, including the seed dry run;
- each blocking check fires on a crafted bad variant;
- the reviewer is advisory;
- publication is immutable;
- the runtime and outcome loaders find a published variant;
- the CLI dry run works.

**Difficulty model** (`tests/unit/test_difficulty.py`, 12 tests):
- WLS is exact on noiseless data;
- the LLTM recovers the radical effects within their CIs;
- a 0.8-logit pack effect is flagged;
- the gates and singular designs are handled;
- predictions are exact on noiseless data;
- the TOST statuses come out right.
- **End to end:** simulated candidates take variants with known δ (0.6 logits per active fault). The real MFRM calibration with common-person linking, followed by the LLTM, recovers 0.6 within its CI and flags no pack.

**Mutation.** Eight deliberate mutations are all caught: TOST sign, inverted weights, chaos feature sign, flag condition, no-op swap, offset sign, config residue and the sensitive-term check. The config-residue mutant first survived and needed a new test.
