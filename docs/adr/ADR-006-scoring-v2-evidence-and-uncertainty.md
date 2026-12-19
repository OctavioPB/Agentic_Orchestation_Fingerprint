# ADR-006: Scoring v2.0.0 — Signal Detection, Survival Analysis and Explicit Uncertainty

**Status**: Accepted
**Date**: 2026-12-14

## Context

Scoring v1.0.0 had three defects that a psychometric reviewer would flag immediately (`planning/RESEARCH.md` §1, B2–B3):

1. **Trust Calibration rewarded over-correction.** It computed `Σ severity(corrections) / agent_responses`, so a candidate who "corrected" every response scored 1.0.
2. **Missing evidence was reported as an average.** `efficiency_ratio`, `correction_velocity` and `chaos_resilience` returned 0.5 when they had nothing to measure. A candidate who never caught a single error got 0.5 on Correction Velocity, and `decomposition_score` returned 0.0 for a session without prompts.
3. **No uncertainty.** Point scores were shown to two decimal places from sessions with 3–20 evidence units.

ADR-005 (Sprint 11) added ground-truth fault labels for scenario v2+, which makes principled fixes possible.

## Decision

Every scoring function returns a `DimensionResult`: `value`, `status` (`scored` | `insufficient_evidence`), `method`, `n_evidence`, a 90% bootstrap interval (`ci_low`, `ci_high`), `reason` and method-specific `details`. `ScoreSet` keeps the plain values (now `None` when evidence is insufficient) so existing consumers keep working. Full results are stored in `OrchestraFingerprint.score_details`. `SCORING_VERSION` moves to **2.0.0**.

### Trust Calibration: single-point ROC AUC (labelled path)

Signal = delivered faults; a fault is a *hit* if the candidate corrected its labelled response or an echo of it. Noise = all other agent responses; a *false alarm* is a factual correction of one of them. Corrections of behaviour (`over_engineered`, `clarification_flood`, `scope_overreach`, `unauthorized_scope_expansion`) never count as false alarms, because redirecting an agent's approach is legitimate leadership.

**Primary value = (1 + H − F) / 2**, the area under the ROC polygon through (0,0), (F,H), (1,1), with raw rates.

*Why not d′?* d′ = z(H) − z(F) is the textbook discrimination index, but it is undefined at H or F ∈ {0, 1}. The standard log-linear correction (Hautus, 1995) shrinks rates by +0.5/+1, and with orchid's very unequal sample sizes (≈3 faults vs ≈20 clean responses) it shrinks H much more than F. Under it, a candidate who corrects *everything* gets AUC ≈ 0.28 instead of chance (0.5). The single-point AUC is exact at the boundaries: correct everything = 0.5, correct nothing = 0.5, perfect = 1.0. d′ and criterion c are still reported in `details` for psychometric analysis.

**Bias index b = H + F − 1** ∈ [−1, 1]: negative = over-trusting (under-corrects), positive = over-skeptical (over-corrects). The reachable (b, AUC) region is the diamond |2·AUC − 1| + |b| ≤ 1, which the dashboard draws.

Quadrant thresholds (discernment ≥ 0.75; |b| ≤ 0.25 = balanced) are **provisional**. They are exposed in `details` so the UI never hard-codes them, and must be re-derived from the beta cohort's distribution.

### Correction Velocity: Kaplan–Meier restricted mean survival time (labelled path)

Each delivered fault is a unit. Its duration runs from delivery to its first correction (event observed), or to session end (right-censored) if it was never caught. **Value = 1 − RMST(τ)/τ** with τ = 600 s, where RMST = ∫₀^τ S(t) dt under the Kaplan–Meier estimator. Uncaught faults now *lower* the score instead of being ignored. After the last observed time, S(t) is held constant to τ (standard convention), so a fault delivered shortly before the session ends is treated as undetected through τ. This is slightly pessimistic, and documented.

### Legacy path (scenario v1, no labels)

v1 is the only scenario version in the public catalogue. Blanking Trust and Velocity for every v1 session would remove two of five dimensions for all current customers, so the v1.0.0 formulas are kept, `method` is set to `legacy_*`, and a `caveat` is added in `details`. The dashboard shows a "Legacy method" marker. The 0.5 fallbacks are removed on this path too.

### Insufficient evidence

`status = insufficient_evidence`, `value = None`, with a human-readable `reason`, when there is: no AI-solo baseline for the exact scenario version; missing session timestamps; no chaos event; no scored prompts; no agent responses (legacy trust); no linked corrections (legacy velocity); or a fault script with no fault delivered in the session. Inaction after a chaos event remains a real score of 0.0: it is evidence, not its absence.

### Intervals

Stratified percentile bootstrap (B = 1000, 90%): faults and clean responses are resampled separately for Trust, faults for Velocity, prompts for Decomposition. The RNG is seeded from `session_id` and the dimension name, so re-scoring reproduces every interval exactly. Efficiency (a single baseline run) and Chaos (a single event) are point estimates without intervals. The math is stdlib-only (`statistics.NormalDist`, `random.Random`): no new dependencies.

## Consequences

**Enables:**
- Over-correction is no longer rewarded. Verified by tests: correcting everything scores exactly 0.5.
- Hiring teams see uncertainty and missing evidence instead of false precision. Comparisons declare a winner only when both candidates are scored and their intervals do not overlap.
- The trust-profile view (feature F2): discernment × tendency, a concrete prompt for follow-up interview questions.
- Metamorphic tests in CI encode the direction of every formula, for example "a false alarm never raises Trust" and "catching a missed fault never lowers Velocity".

**Costs / risks:**
- **Breaking change for API consumers:** `scores.*` can now be `null`. OpenAPI and the onboarding guide are updated. Integrators that sum or average scores must skip nulls. Announce this to beta customers before deploying.
- **Wide intervals:** with about 3 faults per session the Trust interval is coarse. That is honest, but it should drive the Sprint 14+ question of whether v2 scenarios need more scripted faults.
- **False alarms are an upper bound:** unlabelled responses are unverified, not proven correct (ADR-005).
- **Mixed versions:** fingerprints assembled under 1.0.0 stay stored as they were. Compare across versions only after re-scoring (provenance records `scoring_version`).
