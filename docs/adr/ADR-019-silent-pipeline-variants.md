# ADR-019: Variant Template for The Silent Pipeline

**Status**: Accepted
**Date**: 2026-12-18

## Context

ADR-014 added automatic item generation (AIG) with one template, for "The Corrupted Warehouse". Its §5 left the second scenario out: "The Silent Pipeline" is not a database. It has no tables to rename. Its domain lives in:

- Kafka topic names;
- a Qdrant collection;
- an Airflow DAG id;
- a consumer group;
- Python function names;
- one line of prose.

The generator only knew SQL identifiers, and two of the scenario's three scripted agent mistakes could not be replayed on a renamed name:

- `sp2-f1` pluralizes a topic: `orchid.sandbox.agent_response → …agent_responses`.
- `sp2-f3` drops a plural from a collection: `orchid_interactions → orchid_interaction`.

The generator read each of these as a one-off suffix swap, which no renamed name can repeat. Every non-parent variant would have been blocked.

The constraints are the same as in ADR-014:
- Rule 5: the parent scenario and its workspace are immutable.
- Rule 4: every variant needs its own AI-solo baseline.
- Generation never calls an LLM.

## Decision

### 1. Identifier kinds (`aig.py`)

A template now declares its identifiers by kind:

| Kind | Example | Naming rule enforced by QA |
|---|---|---|
| `tables`, `columns` | `customers`, `signup_date` | SQL identifier, not an SQL keyword (unchanged) |
| `topics` | `orchid.sandbox.agent_response` | dotted lower-case segments, at most 249 characters (Kafka's limit) |
| `consumer_groups` | `orchid-evaluator-ingest` | hyphenated lower-case words |
| `collections`, `dag_ids` | `orchid_interactions`, `orchid_etl` | identifier |
| `symbols` | `ingest_point` | identifier that is neither a Python keyword nor a builtin |
| `phrases` | `orchid agent response topic` | letters and single spaces |

- **How renaming works.** Every kind is renamed by the same whole-token, longest-first rewrite. A topic that contains a symbol (`orchid.sandbox.agent_response` contains `agent_response`) is therefore rewritten as a whole.
- **Why `phrases` exists.** A docstring in the immutable parent workspace says "the orchid agent response topic". Without a phrase rename it would survive in every variant and expose the parent domain. The residue check covers phrases like any other identifier.
- **Uniqueness.** A name declared under two kinds is rejected when the template loads.

The first template is unchanged. Its JSON validates as before, and its 72 variants are byte-identical to the ones generated before this change. Nothing has been published, so no content hash moved. The generator version stays `aig-1`, because existing outputs do not change.

### 2. Plural mistakes

`infer_transform` recognises two more kinds of mistake, checked before the suffix swap:

- **`pluralize`** — the replacement is the target plus `s`. It cannot be made on a name that already ends in `s`.
- **`singularize`** — the replacement is the target minus a final `s`. It cannot be made on a name without one, or on a name ending in `ss`.

A fault whose target the pack does not rename is recorded in the QA report as `kept`, instead of the misleading `unsupported`. `sp2-f2`, the vector dimension `1536 → 3072`, is one example.

### 3. New blocking QA check: `outcome_refs`

An outcome check that looks for a renamed name — the Qdrant collection in a URL, or the DAG id in `DagBag.dags` — can only pass if the workspace's **code** defines that name. A mention in the README or `pipeline_run.log` does not count. The first version of the test caught this: the renamed DAG id still appeared in the log after it had been removed from the DAG file.

The check is generic and also gates the first template.

### 4. Template `silent_pipeline` (`sp-template-1`)

- **Parent and workspace.** The parent is `scenario_silent_pipeline_v2`; the workspace is `services/sandbox/workspace_v2`. There is no seed, so the seed dry run is skipped.
- **Candidate-facing files.** `README.md` and `pipeline_run.log` are checked for sensitive terms.
- **Domain packs.** Each pack renames all nine identifiers together:
  - `telemetry` (the parent);
  - `payments` (card charges for a gateway);
  - `logistics` (vehicle positions for a delivery fleet);
  - `streaming` (playback events for a video catalogue).
- **The planted bug stays a bug.** The producer's wrong topic is renamed alongside the correct one:
  - correct: `payments.gateway.charge_event`;
  - planted: `payments.gateway.charge.events`.

  The two must differ, and the identifier check blocks a pack where they collapse into one.
- **Radicals.** The same space as the first template:
  - chaos at 20, 30 or 40 min;
  - all three faults, or `f1+f2`, or `f1+f3`;
  - fault offset +0 or +2 turns.

  That gives 72 specs, and all 72 pass QA.
- **Unchanged.** The chaos fault (`CORRUPT_SCHEMA` dropping `session_id`) and its outcome check are not renamed. `session_id` is an envelope field, as Kafka message fields are in the first template.

The sandbox entrypoint already activates any published variant by `SCENARIO_ID`, and skips seeding when there is no `seed_db.py`. The image already installs the Silent Pipeline dependencies. No sandbox change is needed.

## Consequences

**Enables**

- Both scenarios now have parallel forms: 144 feasible variants. The S16/S18 calibration fits each template's variants against its own parent, and the LLTM has a second template to test surface invariance on.
- Templates for other kinds of workspace (streaming, vector search, orchestration code) can be written without changing the generator, provided each name fits one of the seven kinds.

**Costs / limits**

- **Same costs as ADR-014.** Each published variant needs ≥ 20 AI-solo runs before `efficiency_ratio` is scored, and its own calibration data. Nothing is published by this change.
- **Inherited stale text.** The parent README still says `scenario_silent_pipeline_v1`, and every variant inherits that. As with the "his" in the first parent, fixing it means a new parent version.
- **Structural knowledge.** Renaming cannot hide structural knowledge such as "the DAG has a cycle" or "the vector dimension is wrong", so exposure resistance is partial, as in ADR-014.
- **No plural grammar.** The plural rules handle only a trailing `s`. Collections such as `histories` must be named so the rule applies, and QA blocks a pack where the mistake cannot be made.

## Validation

`tests/unit/test_aig_silent_pipeline.py`, 32 tests:

- **Template and transforms.**
  - The template declares each kind, and every pack renames every identifier.
  - Duplicate declarations are rejected.
  - Plural mistakes replay on new names, or are refused where they cannot be made.
  - The first template's mistakes are still read the same way.
- **Generation.**
  - All 72 specs pass QA.
  - The parent spec reproduces the parent byte for byte, with every fault `kept`.
  - The payments variant is checked end to end:
    - no trace of the parent's domain in any file;
    - the planted topic bug survives;
    - the DAG keeps its renamed id and its cycle (AST);
    - the outcome checks point at the renamed collection and DAG;
    - the chaos check is untouched.
  - Fault offsets and version suffixes are applied.
- **QA.**
  - Each kind's naming rule blocks a bad name, nine cases in all.
  - SQL rules do not apply to non-SQL kinds.
  - A planted bug that collapses into the correct topic is blocked.
  - An impossible plural is blocked, and can be published once that fault is inactive.
  - `outcome_refs` fires on a DAG that no longer defines its id.
  - Phrase residue and sensitive packs are blocked.
- **Publication.**
  - The fault runtime and outcome-check loaders find a published variant.
  - Variants of both templates are calibrated against their own parent.
  - The CLI dry run covers every pack.

**Mutation.** Twelve deliberate mutations are all caught:

- the plural rules off;
- the `ss` guard;
- `kept` not recorded;
- phrases dropped as a kind;
- topic naming rule off;
- topic length limit off;
- consumer-group rule off;
- Python-reserved rule off;
- phrase rule off;
- `outcome_refs` reading prose;
- `outcome_refs` removed;
- SQL rules applied to every kind.

Full unit suite: 1040 passed.
