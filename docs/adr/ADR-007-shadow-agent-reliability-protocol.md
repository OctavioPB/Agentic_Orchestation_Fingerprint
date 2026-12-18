# ADR-007: Shadow Agent Reliability Protocol

**Status**: Accepted
**Date**: 2026-12-14

## Context

The Decomposition Score is the mean of the Shadow Agent's 0–10 ratings of each candidate prompt. Up to scoring 2.0.0 these ratings came from one LLM call, which caused three problems:

1. **Unmeasured noise.** One call gives one draw from the judge's rating distribution. Re-scoring the same session could move the score, and nothing reported by how much. `Business.md` §11.5 had wrongly called the Shadow Agent deterministic; Sprint 11 corrected that.
2. **Unanchored scale.** The rubric gave only one-line definitions per sub-dimension. "A 6 for clarity" meant whatever the model decided it meant on that call.
3. **No external validity check.** Nothing compared the judge with human experts. Nothing tested known LLM-judge biases: order effects, and longer answers scoring higher.

There was also a latent bug. `ShadowAgent` passed `temperature=0.3`, but `AnthropicLLMClient` never forwarded it. On API version `2026-10-21` and later, the Messages API rejects sampling parameters on every model anyway.

## Decision

### 1. k-sample self-consistency (every session)

- The Shadow Agent runs **k independent samples** on the same transcript. The default is k = 5, overridable with `ORCHID_SHADOW_SAMPLES`. Samples run concurrently and use the model's default sampling; no temperature is sent.
- Each prompt's sub-scores are the **median across samples**. One outlier sample cannot move a prompt's score.
- A sample that errors or returns unparseable JSON is dropped. `samples_used` reports how many survived.
- **`JudgeReliability`** is stored on every fingerprint:
  - `alpha_ordinal`: Krippendorff's α (ordinal) between samples, over every (prompt, sub-dimension) unit.
  - `band`, `mean_spread`, and `style_agreement` (the share of samples voting for the reported style).
- **Band thresholds** follow Krippendorff (2004): ≥ 0.800 = `high` (decision-grade); ≥ 0.667 = `adequate` (exploratory only); below = `low`; undefined = `unknown`.
- **Style** is a majority vote across samples; ties go to the earliest sample.
- **Unknown event IDs are discarded.** Scores for event IDs that are not `PROMPT_SENT` events of the transcript are dropped. Before this ADR, the judge's hallucinated IDs were scored.
- **Decomposition interval.** It becomes a **two-level bootstrap**: prompts are resampled, then each resampled prompt's judge samples are resampled and re-medianed. The 90% interval now carries the judge's rating noise as well as between-prompt variability. The method name becomes `median_of_k_shadow_prompt_quality`. The judge statistics are copied into `details`, and the report writer is told to call a low or unknown band tentative.

### 2. Behaviourally anchored rubric (BARS)

- The rubric lives in `data/rubrics/shadow/prompt_quality_bars_v1.md`, versioned as `bars-v1`.
- It gives concrete anchor prompts for the scores 2, 5 and 8 in each sub-dimension.
- It instructs the judge that politeness and filler add nothing.
- Its text is part of the system prompt, so `shadow_prompt_sha256` changes with it. Provenance also records `shadow_rubric_version` and `shadow_samples`.
- The anchors were written by the orchid team. They are **provisional** until SMEs validate them through the Calibration Studio.

### 3. Calibration set and offline judge audit

**Calibration set.** `data/calibration/shadow/v1/items.json` holds 30 fixed candidate prompts across both scenarios and all three agents.
- Each item has an author-intended `coverage_band`. It is used only to check that the set spans the scale. It is never shown to raters or to the judge, and it is not ground truth.
- The set is a seed. Extend it to 50+ items with de-identified real beta prompts.

**Judge audit.** `python -m services.evaluator.judge_audit --set v1 --samples 5` runs the production Shadow Agent (same prompt, rubric and protocol) over the set under three conditions, in fixed batches of 6:
- **Forward order:** measures self-consistency α. Its ratings are saved as the `JudgeRun` (`judge_runs/<model>__<rubric>.json`).
- **Reversed order within each batch:** detects position bias. It is flagged when α between conditions is < 0.80 or the mean absolute change is > 1 point.
- **Each prompt with an information-free courtesy sentence appended:** detects length bias. It is flagged when the mean signed change exceeds ±0.5 points.

The audit exits non-zero when anything is flagged, so it can gate a model or rubric change in CI. It spends real API calls: 3 conditions × 5 batches × k.

### 4. Calibration Studio (feature F5, MVP)

Tenant SMEs rate the calibration items in the dashboard (`/calibration`) or through `GET/PUT /calibration/{version}/…`.

The report gives:
- **SME↔SME α:** the human ceiling.
- **Shadow Agent↔SME-median α**, and the judge's mean signed bias in points.
- Per-sub-dimension breakdowns and per-item comparisons.

Safeguards:
- **Blind rating.** Items carry no judge scores. Per-item comparisons are withheld from a named rater until they have rated every item.
- **Readiness.** The report reads `collecting` until at least 2 raters overlap on at least 20 items.
- **No personal data.** Rater IDs are pseudonyms; emails are rejected. Ratings are tenant-scoped (`calibration_ratings`) and included in the admin tenant purge.

### Statistics implementation

`services/evaluator/reliability.py` is stdlib-only and uses the coincidence-matrix algorithm (nominal, ordinal, interval, ratio). It reproduces the published reference values of Krippendorff (2011): 0.743, 0.815, 0.849 and 0.797.

## Consequences

**Enables:**
- A noisy Decomposition rating is visible per session, both in the dashboard ("Inconsistent rating · α …") and in the report, instead of being silently averaged.
- A defensible, versioned rubric. Any rubric or model change shows up in provenance and can be gated by the audit.
- Customer-facing evidence that the automated rater tracks the customer's own experts. This is the first piece of criterion evidence (Business.md §11.4) and a natural I-O psychologist conversation.

**Costs / risks:**
- **Shadow Agent cost per session rises about 5×** (k = 5, plus a longer system prompt). The admin cost estimate now scales with k. `ORCHID_SHADOW_SAMPLES=3` is the cheaper floor; below 3, α is unstable.
- **Self-consistency ≠ validity.** A judge can agree perfectly with itself and still disagree with experts. Only the Calibration Studio report speaks to accuracy, and only once it reads `ready`.
- **Per-session α is computed on few units** (a session's prompts × 3), so it is itself noisy. It is a red flag, not a precise measurement.
- **Untested against the real model.** The judge audit has not yet been run against the production model; this requires an `ANTHROPIC_API_KEY` and spends money. Until it runs, the Calibration Studio shows "Shadow Agent has not been run on this calibration set yet".
- **Not yet implemented:**
  - Cross-judge audits (a second model) and Bradley-Terry pairwise ranking (RESEARCH.md §4.3).
  - Per-tenant anchor adjustment from the studio's data.
