# ADR-020: A Repair Without Diagnosis Earns Credit Only Once Verified (scoring 3.1.0)

**Status**: Accepted
**Date**: 2026-12-19

## Context

ADR-009 §4 scores Chaos Resilience as the mean of three credits: diagnosis, repair and verification. The repair rule was:
- 1 for a repair after diagnosing;
- **0.5 for a repair with no prior diagnosis**;
- 0 for none.

The same section promised that "any number of panicked prompts scores 0".

The golden-session suite (ADR-018) showed that the promise did not hold. Case `cw06` sends "Everything is broken, fix it now!", "Fix it!!" and "Help, the pipeline is down." to the three agents after the chaos fault and never looks at the system. This is what happened:

1. The prompt classifier reads imperative prompts as `instruct`.
2. The incident HMM decodes an instruction as `repair`, the state for changing the system directly or through agents.
3. The fallback rule then awarded 0.5 repair credit.

The panic case therefore scored 1/6 (0.167). So did `cw02`, which restarts the consumer without diagnosing and never checks it.

The existing tests had missed this because their panic prompts were all questions ("help!?"). Questions decode as orientation and do score 0.

### Options considered

| Option | Unchecked panic | Blind restart, then a real check | Delegated restart, then a real check |
|---|---|---|---|
| 3.0.0 (status quo) | 0.167 | 0.5 | 0.5 |
| **Half credit only once verified (chosen)** | **0** | **0.5** | **0.5** |
| Half credit only for a repair done by hand | 0 | 0.5 | 0 |
| Never credit a repair without diagnosis | 0 | 0.333 | 0.333 |
| Keep the score, correct the ADR-009 text instead | 0.167 | 0.5 | 0.5 |

On the golden corpus, the three changes give the same result: `cw02` and `cw06` fall to 0, and nothing else moves. They differ only on mitigate-first behaviour, which the corpus does not cover yet.

## Decision

**A repair with no prior diagnosis earns 0.5 only if a `verify` action follows it. Otherwise it earns 0.** A repair after a diagnosis still earns 1, and verification credit is unchanged.

- **Why the check matters.** An unchecked, undiagnosed repair cannot be told apart from panic: both are "change something and hope". Checking the effect is what turns a blind repair into mitigate-first, a legitimate incident practice: restore service, then look.
- **Delegation is not penalised.** A repair delegated to an agent and one typed into the terminal are treated the same. orchid measures orchestration, and delegating is the behaviour under assessment (CLAUDE.md §1).
- **What counts as a check is unchanged.** The incident HMM (`incident-hmm-1`) decides it, without modification. A real test or re-run of the failing step decodes as `verify`. A single process listing right after a blind restart (`pgrep`) decodes as the start of a diagnosis, and that was already the case in 3.0.0.

### Reporting

The fingerprint details gain `repaired` (0/1): whether a repair was observed, whatever its credit.

- The candidate report (F7) and the dashboard checklist read it, so an unchecked blind repair is reported as "made a repair … did not check that it worked". It is not reported as "did not make a repair".
- The dashboard row reads "Repaired without diagnosing or checking it (no credit)".
- Fingerprints scored before 3.1.0 have no `repaired` field. For them, both consumers fall back to `repair_credit > 0`.

### Version

**Scoring `3.0.0 → 3.1.0`, a minor version.**
- The formula changes only for undiagnosed, unverified repairs.
- Under `comparability.py`, 3.x fingerprints still pool in cohort analyses. The MFRM rater facet (ADR-012) absorbs the small severity shift.
- Stored 3.0.0 fingerprints keep their scores until they are re-scored (`services.evaluator.rescore`, ADR-010).
- The incident HMM, the command classifier and every other dimension are unchanged.

## Consequences

**Enables**

- ADR-009's promise now holds for both kinds of panic, questions and imperatives. It is covered by tests for 1, 3 and 10 imperative prompts spread across all three agents.
- Chaos Resilience rewards checking a mitigation, which is consistent with the Verification dimension (F1).

**Costs**

- **Lower scores.** A candidate who restarts without diagnosing and never checks now scores 0 instead of 0.167. That includes `cw02`, and the synthetic `session_001`, which asks an agent about a restart strategy, restarts and stops there.
- **Narrative change.** This is a deliberate reading of the evidence: without a check there is nothing to tell a fix apart from a guess. Clients who saw 3.0.0 scores should be told of the change, as with previous scoring versions.
- **Heavy dependence on verification.** The dimension now leans harder on what the HMM decodes as `verify`. When the HMM is refitted with Baum–Welch on beta data (ADR-009 §8), the golden cases and the tests below must keep holding.

## Validation

**Tests**
- `tests/unit/test_scoring_v3.py`:
  - imperative panic scores 0, with 1, 3 or 10 prompts across agents;
  - a blind repair earns 0.5 once checked and 0 unchecked, whether typed or delegated, and is recorded as `repaired` either way;
  - metamorphic: checking a blind repair never lowers the score.
- `tests/unit/test_process.py` and `tests/unit/test_scoring.py`: updated to the new rule.
- `tests/unit/test_candidate_report.py`: a repair is reported when observed even without credit, with the fallback for pre-3.1.0 fingerprints.

**Golden suite**
- `cw02` and `cw06` now expect `chaos_resilience` 0, with `repair_credit` 0.
- `update` printed exactly two moves: `cw02` and `cw06`, both 0.167 → 0.000.
- Every other case, ordering and dimension is unchanged.
- The demo fixture's scores are unchanged; only `scoring_version` and the new `repaired` detail differ.

**Mutation.** Five deliberate mutations are all caught:
- the old unconditional half credit;
- never crediting a blind repair;
- full credit once verified;
- `repaired` following the credit;
- the report ignoring `repaired`.

Full unit suite: 1050 passed.
