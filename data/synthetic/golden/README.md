# Golden sessions

Scripted synthetic sessions with designed behaviours. They make up the scoring regression suite (ADR-018). Every session here is synthetic: no real candidate data (CLAUDE.md Rule 1).

| Path | What it is |
|---|---|
| `cases/*.json` | One case each: a timed script, the stand-in judge profile, and the expected scores |
| `orderings.json` | Pairwise claims across cases ("A scores higher than B on X, because …") |
| `baselines/<name>/` | Synthetic AI-solo distributions a case can opt into with `"baseline": "<name>"` |
| `snapshot.json` | Exact scores under the current instrument versions. Generated; do not edit by hand |

## Commands

```bash
python -m services.evaluator.golden check    # what CI runs (via tests/unit/test_golden.py)
python -m services.evaluator.golden diff     # drift table against the snapshot; writes nothing
python -m services.evaluator.golden update   # rewrite the snapshot after a version bump
```

## When the check fails

- **`expectation` or `ordering`:** the change breaks a validity claim. Fix the change. Edit the case only if the claim itself was wrong, and say why in the case's `intent`.
- **`drift`:** a score moved while no version string changed.
  - If the change was not meant to move scores, find out why it did.
  - If it was meant to:
    1. Bump the right version: `SCORING_VERSION`, `COMMAND_CLASSIFIER_VERSION` or the incident HMM version.
    2. Run `golden update`.
    3. Put the printed drift table in the pull request.
- **`version`:** a version was bumped. Run `golden update` and review the drift table.

## Adding a case

1. Write `cases/<id>.json`. Start from an existing case.
2. Write the `intent` first, in a sentence or two: the behaviour the case shows.
3. Give every `reply` step an `expect_fault`, so the case fails if the scenario stops delivering the fault it relies on:
   - the fault id the reply must carry;
   - or `"none"` for a reply that must be clean.
4. Set `expect` from what the behaviour *should* score, not from what the scorer happens to produce today. If they disagree, that is a finding to investigate.
5. Run `golden update`, then `golden check`.
