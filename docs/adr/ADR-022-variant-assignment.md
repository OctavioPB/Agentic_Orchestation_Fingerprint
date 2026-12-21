# ADR-022: Assigning Scenario Forms to Candidates

**Status**: Accepted
**Date**: 2026-12-21

## Context

ADR-014 and ADR-019 let orchid generate variants of a scenario ("forms") from a template, and ADR-014 §4 measures whether each form is as hard as its parent. ADR-014 §5 left one thing out on purpose: who decides which form a candidate takes. Until now the client picks a scenario id. With only that option:

- **Exposure is not controlled.** Clients tend to reuse the scenario id that worked last time, so one form carries most of the traffic and leaks first.
- **Retakes repeat content.** Nothing stops a candidate who retakes the assessment from getting the same form, or a form with the same table and column names.
- **Linking rests on an assumption.** The MFRM calibration (ADR-012) puts forms on one scale either through candidates who took several forms (`common_persons`) or by assuming that each form's candidates come from the same population (`equivalent_groups`). When clients choose forms, that assumption is a hope. When orchid assigns forms at random, it holds by design.
- **New forms can never be calibrated.** A form gets calibrated only after candidates take it. If only calibrated forms are ever used, a new form never gets data.

The policy decides what candidates see, so it needs rules that can be audited, not discretion.

### Constraints

- **Rule 4.** `efficiency_ratio` needs AI-solo runs of the same form. An assignment must never be the reason it is `null`.
- **Rule 5.** Forms are immutable. Assignment picks among published forms and never edits one.
- **Fairness.** Candidates compared by a client should take forms of equal difficulty, or at least forms that are not known to differ.
- **Multi-tenancy.** Candidate ids are unique only within a tenant, and calibration is per tenant. Exposure, however, is a global risk: a leaked form leaks for everyone.

## Decision

### 1. Clients may ask for a template

`POST /sessions` accepts **either** `scenario_id` (unchanged behaviour) **or** `template_id`, plus `field_test` (template requests only). The API resolves the template to one form *before* the session exists. Everything downstream (sandbox, faults, outcome checks, scoring) therefore sees an ordinary scenario id.

`ScenarioEngine.provision_from_template` does the same from the orchestrator and loads the config of the form it gets back.

### 2. Eligibility (`services/orchestrator/assignment.py`, `assign-1`)

A family is the template's parent plus every published variant of that template. Each form is either put in a pool or excluded with a recorded reason. The checks run in this order:

| Check | Reason when excluded |
|---|---|
| A variant needs a passing QA report (ADR-014 §3); the parent is hand-authored | `qa_not_passed` |
| At least `MIN_BASELINE_RUNS` (20) AI-solo runs of that exact form | `no_ai_solo_baseline` |
| The candidate has not taken this form | `already_taken` |
| The candidate has not taken any form with this domain pack (same pack = same names) | `seen_domain_pack` |
| The form is not calibrated as `different` from the parent | `different_difficulty` |
| The form is the parent or calibrated as `parallel` → **operational** pool | — |
| The form is `undetermined` or uncalibrated → **field-test** pool if `field_test`, else excluded | `not_yet_parallel` |

Form status comes from the tenant's latest psychometric report (`forms[template_id]`, ADR-014 §4). Without a report, every variant is uncalibrated.

If no form is in either pool, the API answers **409** with every form and its reason, and creates no session.

### 3. Selection: randomized and exposure-balanced

1. **Pool draw.** If the client opted into field testing and both pools are non-empty, the field-test pool is drawn with probability `field_test_share` (default 0.2, at most 0.5). If only one pool is non-empty, that one is used.
2. **Band.** Within the drawn pool, keep the forms whose global session count is at most the pool's minimum plus `balance_slack` (default 1).
3. **Draw.** Pick one form of the band uniformly at random.

All randomness comes from `seed = sha256("assign-1|tenant|candidate|template|attempt")`, where `attempt` counts the family's forms the candidate already took.
- The same request gives the same form, so retries are idempotent.
- The draw is unrelated to anything about the candidate except the id, which is what makes `equivalent_groups` hold by design.

Simulations in the tests confirm the properties:
- After 400 sequential assignments, exposure stays within `slack + 1`.
- Draws inside the band are close to uniform.
- Two halves of a candidate pool receive the forms in the same proportions.
- The field-test share comes out as configured.

### 4. Audit record

Each assignment stores an `AssignmentRecord` in `form_assignments` with:
- the policy;
- the attempt;
- the eligibility and reason of every form;
- the drawn pool;
- the band;
- the seed;
- the chosen form;
- the global exposure snapshot.

`GET /sessions/{id}/assignment` returns the record **without the exposure counts**, because they would reveal other tenants' volume. `verify()` recomputes the seed, the pool draw and the pick from the public part. A record whose form, seed, attempt, band or pool was changed fails verification.

`GET /assignment/templates` lists the families. `GET /assignment/templates/{id}/pool` shows which forms a candidate could get and why the others are excluded. Neither endpoint returns counts.

Template ids are matched against the catalogue and never used as a raw path. The tenant and candidate purges delete assignment rows.

**Dashboard (Sprint 27).** The Assignment page previews the pool for a template, optionally for one candidate and with field test on or off. It shows each form's calibration and its outcome in words, and warns when a template request would get a 409. The session page shows the assignment record of a session started from a template: the form, pool, attempt, band size, policy and every form considered. The dashboard does not start sessions. `POST /sessions` makes a session active at once, and only the orchestrator also provisions its sandbox.

## Consequences

**Enables**

- Exposure is spread over every eligible form, and a retake never shows the same names twice.
- `equivalent_groups` linking holds by design for template sessions, and retakes add `common_persons` links on top.
- New forms collect calibration data through an opt-in, bounded field test. They never displace calibrated forms for most candidates.
- Each assignment can be explained and re-checked: "you got form X because forms A and B were excluded for these reasons, and X was drawn from band {X, Y} with this seed".

**Costs and limits**

- **Nothing is assignable today.** No form has 20 AI-solo runs yet, so every template request answers 409 with `no_ai_solo_baseline`, the parent included. This is deliberate (rule 4). Template assignment starts working once the AI-solo runs for a form are approved and run.
- **Field-test forms are less certain.** A candidate on a field-test form is still scored, and MFRM still adjusts for the form, but that form's difficulty is less certain. The record says `pool: field_test`, and clients opt in.
- **Retakes can run out.** With `avoid_seen_packs`, a candidate who has seen every domain pack cannot retake. The 409 says so.
- **Concurrent requests.** Two requests at the same moment can read the same counts and pick the same form. The slack absorbs this, and the imbalance it allows is bounded by concurrency, not by volume.
- **No content change.** No scenario, persona or score changes. `SCORING_VERSION` stays 3.1.0.

## Validation

**Policy** (`tests/unit/test_assignment.py`, 25 tests):
- every exclusion reason;
- that `different` forms are never drawn;
- retake rules;
- determinism and the tenant in the seed;
- the band;
- balance over sequential simulations with slack 0, 1 and 2;
- uniformity within the band;
- independence from the candidate split;
- the field-test share at 0, 0.2 and 0.5;
- record verification against six kinds of tampering;
- the public record;
- statuses from a forms report;
- loading a real family, rejection of unknown and path-like ids, and a published variant in a scratch repository with QA and baseline files.

**API and engine** (`tests/unit/test_assignment_api.py`, 16 tests):
- template sessions;
- field-test sessions;
- unchanged fixed-scenario sessions;
- request validation;
- the 409 that creates no session;
- 404 for an unknown template;
- the cross-tenant 403;
- tenant scoping of history and calibration;
- pool and record endpoints without exposure;
- purge coverage;
- `provision_from_template`.

**Mutation.** 13 deliberate mutations are all caught:
- the operational status set;
- `different` allowed;
- the baseline boundary;
- pack avoidance;
- band width;
- the share inverted;
- a pick that ignores the seed;
- exposure leaked;
- attempt counting;
- verification of the pool draw;
- the tenant dropped from the seed;
- parent status;
- QA ignored.

The pool-draw mutant first survived: changing only the pool was already caught by the band check. It needed a test that forges pool, band and form consistently.
