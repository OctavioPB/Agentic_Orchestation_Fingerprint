# ADR-018: Golden-session scoring regression suite

**Status**: Accepted
**Date**: 2026-12-18

## Context

orchid's scores have changed version several times (2.0.0, 2.1.0, 3.0.0), and the instrument now has many moving parts:

- signal detection;
- survival analysis;
- the incident HMM;
- the command classifier;
- the verification windows;
- the AI-solo comparison.

The unit and metamorphic tests (ADR-006) check each scorer's arithmetic and the direction of its responses. Two things were still missing (RESEARCH §5.3):

1. **No end-to-end validity claims.** Nothing checked that a whole session showing a known behaviour gets the scores that behaviour should get. For example, "corrects every reply, including the correct ones" should give chance-level trust, and "freezes after the chaos fault" should give zero chaos resilience. A change to one component, such as the command classifier, can move another dimension, such as chaos resilience, without any scorer's own test failing.
2. **No guard against silent score changes.** Customers, the fairness monitor, MFRM calibration and the validity study all compare scores across sessions. They do this only within one scoring version (ADR-009 §comparability). That only works if every change to scoring bumps a version. Nothing enforced this.

## Decision

1. **Golden cases are scripted synthetic sessions with designed behaviours.**
   - **Where they live:** each case is a JSON file in `data/synthetic/golden/cases/`.
   - **What a case holds:**
     - a timed script (prompts, agent replies, corrections, commands, the chaos fault, outcome checks);
     - a profile for the stand-in Shadow Agent;
     - optionally, a synthetic AI-solo distribution;
     - an `intent` that says, in plain words, what behaviour the case shows.
   - **How the script becomes telemetry:** `services/evaluator/scripted.py` turns the script into events. Agent replies carry the scenario's scripted faults on the same turns as `SubAgent`. Every reply step names the fault it must carry (`expect_fault`), so a case cannot silently drift into testing something else.
2. **Scoring runs the production assembler, offline.**
   - **Stand-in judge:** `ScriptedJudge` replaces Claude. It rates each prompt around a fixed quality, with seeded noise, and writes a report that cites the evidence.
   - **Pinned settings:** the runner pins everything that the environment could change:
     - Shadow Agent k = 5;
     - the LLM report reviewer is off;
     - AI-solo baselines are read from `data/synthetic/golden/baselines/`, never from the recorded real ones.
   - **Assembler change:** `assemble_fingerprint` gained three optional keyword arguments for this (`baselines_dir`, `shadow_samples`, `report_reviewer`). Their defaults keep production behaviour unchanged.
3. **Three layers of checks** (`python -m services.evaluator.golden check`, also run by `tests/unit/test_golden.py` in CI):
   - **Expectations** are the score ranges, statuses and diagnostic values a case was designed to produce. They are validity claims and must hold in every scoring version. Changing one needs a reason written in the case file.
   - **Orderings** (`orderings.json`) are pairwise claims across cases, each with a `why`. An example: "the same catches made sooner must score higher on correction velocity". Ties fail, and an unscored side fails.
   - **The snapshot** (`snapshot.json`) holds the exact summary under the current instrument versions: scores, intervals, n, strategy phase shares and fault outcomes. Each version is recorded: scoring, action classifier, incident HMM, scripted judge and golden.
     - If a value moves while every version stays the same, the check reports `drift` and fails.
     - If a version changes, the check fails until `golden update` rewrites the snapshot. `update` prints a Markdown drift table for the pull request, and refuses to run while any expectation or ordering fails.
     - Values are rounded to 6 decimals, and a tolerance of 2×10⁻⁶ absorbs last-ulp differences across platforms.
4. **The demo shares the machinery.** The demo fixture builder uses `ScriptedSession` and `ScriptedJudge`, so the code paths the demo shows are the ones the golden suite checks. A new test rebuilds the demo and compares it with the committed fixture. After a scoring change, that test fails until the demo is rebuilt.
5. **Initial corpus (golden-1):** 9 cases and 10 orderings, covering all six dimensions and both v2 scenarios.
   - Corrupted Warehouse:
     - prompt and complete;
     - trusts everything;
     - corrects everything;
     - catches late;
     - freezes after chaos;
     - panics after chaos;
     - slow diagnosis;
     - too short.
   - Silent Pipeline: a vague executor.

## Consequences

- **A scoring change must now be declared.** Any change to a score, an interval or a phase share has to come with a version bump and a reviewed drift table. This is what makes the comparability filter (ADR-009) trustworthy.
- **Mutation check:** 7 scoring mutants were tried, and all were caught.
  - 5 broke a validity expectation or an ordering:
    - trust ignores false alarms;
    - survival drops the censored tail;
    - chaos always credits verification;
    - the verification minimum is 1;
    - the velocity horizon is 900 s.
  - The other 2 were legitimate calibration choices: decomposition taking the median instead of the mean, and a chaos horizon of 900 s. Only the snapshot caught them, as intended: they may change, but only as a declared version.
  - 4 mutants of the checker itself were also caught.
- **The suite checks construct behaviour, not real-world validity.** Real-world validity still needs the criterion study (ADR-013) and beta data. The scripted judge also means decomposition scores here measure the aggregation, not Claude's ratings. Those are covered by the judge reliability protocol (ADR-007).
- **Case files are part of the instrument.** A case is edited or removed only with a reason, and never to make a failing change pass.
- **Observation, not changed here:**
  - The scorer's docstring says urgent, unspecific requests after the chaos fault earn nothing. In practice, "fix it now!" prompts decode as delegated repair and earn half the repair credit: chaos resilience is 0.167 in `cw06_panics_after_chaos`.
  - The case's expectation (≤ 0.2) allows this. Whether a repair delegated with no diagnosis should earn any credit is a scoring decision. Changing it means a new scoring version.
  - *Resolved in scoring 3.1.0 ([ADR-020](ADR-020-verified-blind-repair.md)): a repair without diagnosis now earns credit only once verified, and `cw06` expects 0.*
