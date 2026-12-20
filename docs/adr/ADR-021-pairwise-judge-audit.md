# ADR-021: Pairwise (Bradley–Terry) Audit of the Shadow Agent Against Rubric Anchors

**Status**: Accepted
**Date**: 2026-12-20

## Context

The Shadow Agent scores every prompt on an absolute 0–10 scale for three sub-dimensions (ADR-007). Absolute scales have two known weaknesses for an LLM judge:

- **Drift.** A judge can become harsher or more lenient across model versions, or simply read "5" differently from a client's SMEs. ADR-007 already measures self-consistency (Krippendorff's α between k samples) and agreement with SMEs. Neither tells us whether the judge still ranks prompts in the same order when the scale's anchors move.
- **Calibration of the scale itself.** The BARS rubric gives a 2, a 5 and an 8 example for each sub-dimension. Nothing so far checks that the judge places those examples where the rubric says they are.

Research §4.3 proposed comparisons instead of absolute ratings. Comparisons are usually more stable than absolute ratings. A Bradley–Terry model turns the preferences into a continuous scale, and asking both orders controls position bias (Shi et al., *Judging the Judges*). The item was listed as pending in Sprints 13 and 19.

## Decision

### 1. An audit, not a new scoring mode

Pairwise judging is added as an **offline audit** of the existing judge, beside `judge_audit` (ADR-007). No fingerprint reads it, and the scoring version does not change.

Replacing absolute scoring with pairwise scoring in production would:
- make every session cost about 6 judge calls per prompt per sub-dimension;
- be a scoring 4.0.0 change.

That decision needs evidence the audit will produce first: does the pairwise scale agree with SMEs better than the absolute one?

### 2. Anchors are the rubric's own examples

`data/rubrics/shadow/anchors_bars_v1.json` (`anchors-v1`) holds the nine example prompts of `prompt_quality_bars_v1.md`: three per sub-dimension, at 2, 5 and 8.
- **Values.** An anchor's value is the rubric's anchored score, not an SME rating.
- **Verbatim check.** A test checks every prompt appears verbatim in the rubric.
- **Immutable.** A new rubric or a new anchor needs a new anchor version.

### 3. The comparison

The judge compares **one sub-dimension at a time**, because the anchors are sub-dimension specific. Every comparison is asked in **both orders**.

The pairwise prompt (`PAIRWISE_SYSTEM_PROMPT`):
- repeats the rubric's sub-dimension definitions and its "never reward length" rule;
- allows `tie`;
- never shows the anchor examples' values, nor the word "anchor".

The plan for each sub-dimension:
- every anchor pair;
- every calibration item against each of that sub-dimension's anchors;
- optionally (`--length-probe`), every item against itself padded with the courtesy filler that `judge_audit` already uses.

| Calibration set v1 (30 items) | Judge calls |
|---|---|
| Base plan | 558 |
| With length probe | 738 |

`--dry-run` prints the count without calling anything.

### 4. The model

Verdicts become scores for the first-shown prompt: 1, ½ or 0, so a tie counts as half a win for each side.

Per sub-dimension, a Bradley–Terry model is fitted over anchors and items together:
- **Fit:** MAP by Newton–Raphson, with a N(0, 2.5²) prior on log-strengths, so a prompt that wins every comparison still has a finite estimate.
- **Uncertainty:** from the inverse negative Hessian. An item's uncertainty is the **contrast SE against the mean of the anchors**, because the scale's location is only fixed by the prior and cancels out in equating.

**Equating.** When the fitted anchors are in the rubric's order, a least-squares line from anchor log-strength to anchor value places items on the 0–10 scale. Scores are clamped to [0, 10]. When the anchors are out of order, no score is produced.

**Brackets.** Each item also gets a model-free **bracket** read straight off its anchor verdicts:
- beating an anchor raises the floor to its value;
- losing lowers the ceiling;
- a tie does both.

A floor above the ceiling (the item beat the 8 but lost to the 2) is reported as *inconsistent*.

### 5. Checks and flags

Thresholds are provisional until a real run exists:

| Check | Flag when |
|---|---|
| Same verdict when the two prompts swap places | < 80 % of both-order pairs agree |
| First-slot preference | the first-shown prompt wins outside 40–60 % of decisive verdicts |
| Anchor order | the fitted anchors are not in the rubric's order |
| Transitivity | > 10 % of decisive triads form a cycle |
| Length probe | a padded prompt's mean score against itself is outside 0.35–0.65 |
| Agreement with the absolute judge (when a `judge_audit` run of the same model exists) | Spearman ρ < 0.60 in a sub-dimension |

**Concordance with another set of ratings.** There are two measures:
- **Spearman ρ** against the anchored scores;
- **bracket hit rate:** the share of ratings that fall within the bracket ± 1 point. A tie means "about this value", not exactly it.

### 6. Calibration Studio

`calibration_report` gains an optional `pairwise` summary, computed against the tenant's SME medians:
- position consistency;
- ρ and bracket hit rate overall, and ρ per sub-dimension;
- the flags.

It holds **aggregates only**. It is therefore shown even to a rater who has not finished rating, and per-item comparisons stay withheld (ADR-007).

The dashboard adds:
- a "Pairwise check against rubric anchors" card;
- a "Pairwise ↔ SME ρ" column, shown only when a run exists.

The API reads the run for the production Shadow model and `anchors-v1`.

## Validation

Scripted fake judges stand in for the LLM in `tests/unit/test_pairwise.py`. Each answers from a synthetic truth:
- for anchors, the rubric's values;
- for items, a fixed heuristic.

**Results by judge:**
- **Fair judge:** passes every check. Anchors are ordered, there are no cycles, the padded prompt ties itself, ρ against the truth is > 0.99, and every bracket contains the truth.
- **Each flawed judge is caught by its own check:**
  - first-slot and second-slot position bias by the position checks;
  - length bias only by the length probe;
  - a judge that reads the scale backwards by anchor order;
  - a coin-flip judge with no order effect by transitivity;
  - a reversed absolute judge by concordance.

**Other checks:**
- **Bradley–Terry fit:** recovers known strengths within 0.15 logits from 400 simulated games per pair.
- **Monotonicity:** turning a loss into a win never lowers a prompt's strength (randomised).
- **Failures:** failed or garbled replies are counted and flagged, never fatal. A replay cassette miss propagates, as in ADR-010.
- **Mutation testing:** 10/10 mutants are detected.

## Consequences

- There is now a way to tell whether the judge's *ordering* survives a change of model or rubric, independent of its absolute calibration.
- It also checks whether the judge respects the rubric's own anchors.
- Running the audit spends real calls: 558–738 per model at the Shadow model's price. As with `judge_audit`, it has not been run against the real model yet.
- With only three anchors per sub-dimension and items compared only with anchors, each item's anchored score is coarse: an SE of about 1.5 points with the fair judge. The bracket is the robust reading. Comparing items with each other would narrow it at quadratic cost.
- The decision to use pairwise judgements in production scoring stays open until the audit has run on the real model and SME ratings exist. It would be scoring 4.0.0.
