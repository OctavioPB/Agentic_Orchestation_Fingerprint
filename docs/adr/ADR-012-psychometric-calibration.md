# ADR-012: Psychometric Calibration — Many-Facet Rasch Scale and Latent Profiles

**Status**: Accepted
**Date**: 2026-12-18

## Context

orchid's dimension scores have three comparability problems that grow with the beta cohort:

1. **Scenarios differ in difficulty.** A 0.7 on `corrupted_warehouse_v2` is not a 0.7 on `silent_pipeline_v2`, but nothing put them on one scale.
2. **The judge drifts.** `decomposition_score` comes from the Shadow Agent. When its model or rubric version changes, its severity changes. Provenance records the version, but nothing estimated or corrected the shift.
3. **Styles are theoretical.** The four style clusters (architect, executor, debugger, delegator) come from synthetic centroids. Real cohorts may not show four styles, and a hard label hides mixed behaviour.

RESEARCH.md §3.3 and §3.5 plan many-facet Rasch measurement (MFRM) and latent profile analysis (LPA) for when beta data exists. Both need about 200 candidates per scenario to be stable. This ADR builds the machinery now, with sample-size gates, so that it switches on as data arrives.

### Constraints

- **Rule 4 / CLAUDE.md §10:** process-only evaluation, no hiring decision. Measures and profiles must not become a ranking or a recommendation.
- **Scores are unchanged.** `SCORING_VERSION` stays 3.0.0. Measures are reported next to the scores, never inside them.
- **No numpy in the services** (like `fairness.py`): pure Python.

## Decision

### 1. MFRM scale (`services/evaluator/mfrm.py`, `mfrm-1`)

- **The model.** A rating-scale model with four facets:

  ```
  log P(X=k)/P(X=k−1) = θ_candidate − δ_scenario − β_dimension − ρ_rater − τ_k
  ```

- **Observations.** There is one observation per (candidate, scenario, dimension), using each candidate's latest fingerprint per scenario. This keeps local independence.
  - Each score is cut into 4 categories at 0.25 / 0.5 / 0.75.
  - Categories that are never observed are collapsed.
  - `insufficient_evidence` is missing data, never a low score.
- **Raters.**
  - For `decomposition_score`, the rater is `shadow_model_id|shadow_rubric_version`.
  - For the deterministic dimensions, the rater is `rules|scoring_version`.
  - Severities are centred within each dimension, so they measure drift between raters of the same dimension.
- **Estimation.** Marginal maximum likelihood by EM on a 21-node grid, with θ ~ N(0, σ²).
  - We chose MML because JMLE is biased with ≤ 6 observations per person.
  - Facets are updated one at a time (Gauss–Seidel Newton steps), because simultaneous steps over-correct.
  - Identification:
    - dimensions centred;
    - thresholds centred;
    - raters centred within each dimension;
    - the population mean is 0.
- **Outputs.**
  - Each element gets a measure, an SE, and infit/outfit (flagged as misfit outside 0.5–1.5).
  - The population σ and the EAP person-separation reliability.
  - `measure_observations` gives one session's EAP θ, posterior SD and percentile against a fixed calibration.
  - An uncalibrated rater is measured at mean severity and flagged. An unknown scenario or dimension is not measured.
- **Equating needs a linking design, and the report states which one holds.**
  - `common_persons`: one connected scenario graph and ≥ 30 candidates who took several scenarios.
  - `equivalent_groups`: otherwise. This is an assumption that every scenario drew candidates from the same population, not a link.
  - `single_scenario`: there is only one scenario, so nothing needs equating.

### 2. Latent profiles (`services/evaluator/profiles.py`, `lpa-1`)

- **The model.** A Gaussian mixture with class-varying diagonal covariances, fitted per scenario version on standardised scores. Profiles are not pooled across scenarios, whose distributions differ.
- **Data.** Dimensions with less than 80% coverage are dropped. Candidates missing any of the kept dimensions are excluded and counted.
- **Choosing k.** k = 1..6, with deterministic k-means++ restarts. The smallest BIC wins among solutions whose smallest profile holds ≥ 5% of candidates. Relative entropy is reported.
- **Membership is soft** ("72% profile 1"). Missing dimensions are marginalised out, which is exact for diagonal covariances.
- **Labels are descriptive** and read off z-scored means, for example "high verification, low efficiency_ratio". They are never judgements.
- **The four theoretical styles are not imposed.** `style_cluster` in the fingerprint is unchanged.

### 3. Gates, storage, delivery

- **Sample-size gates.**
  - Fewer than 50 candidates: `insufficient_data`, nothing is fitted.
  - Fewer than 200 per scenario: `exploratory`.
  - Otherwise: `calibrated`.
- **Report and storage.** `services/evaluator/psychometrics.py` builds one report per tenant. It is stored in `psychometric_calibrations` and holds aggregates only, no candidate ids.
- **Calibration is per tenant.** Pooling across tenants would share customers' candidate data, and would need consent and a contract change.
- **Weekly DAG.** `orchid_psychometric_calibration`.
- **API.**
  - `POST /psychometrics/calibrate`
  - `GET /psychometrics/calibration`
  - `GET /sessions/{id}/measurement`
- **Dashboard.** The `/measurement` page.

## Validation

The tests fit simulated cohorts with known parameters (`tests/unit/psychometric_sim.py`):

- **MFRM, 400 candidates with 60 linking candidates.**
  - The scenario gap is recovered within ±0.25 logit of 1.0.
  - The rater drift is recovered within ±0.3 of 0.8.
  - Dimension order: r > 0.95.
  - σ is recovered within ±0.25.
  - EAP θ correlates with true θ at r > 0.8.
  - Reliability is above 0.6.
  - Nothing misfits.
- **Behaviour of the measure (metamorphic tests).**
  - The same categories on a harder scenario measure higher.
  - The same categories from a harsher rater measure higher.
  - The measure is monotone in performance.
- **Mutation testing.** Five mutants were all caught:
  - the facet step sign;
  - the threshold step sign;
  - rater centring;
  - the rater sign in the offset;
  - the percentile sign.
- **LPA, 3 simulated profiles.**
  - BIC picks k = 3.
  - Means are recovered within 0.05.
  - The membership argmax matches the true profile for more than 95% of candidates.
  - Homogeneous data gives k = 1.

## Consequences

- **Measures are not scores.** Customers see θ, a percentile and profile membership next to the six scores. The page and the API mark exploratory status, and the disclaimer says they are not hiring signals.
- **Rater drift becomes visible.** A Shadow Agent model upgrade appears as a severity shift in the rater table, and the scale corrects for it.
- **Category cut points lose information.** The scores are continuous, but MFRM needs categories. The cut points are versioned (`mfrm-1`), and changing them requires a new version.
- **Equivalent groups is a weak link.** Until candidates take more than one scenario, cross-scenario comparisons rest on an assumption the report states. A customer who wants real equating needs some candidates to take two scenarios. A short anchor scenario is a future option.
- **Deletion requests.** A GDPR purge does not rewrite stored calibrations. They hold no per-candidate data, and the next weekly run recomputes them without the deleted candidate.
- **Cost.** Calibration with 400 candidates takes about 2 s, and LPA with 300 candidates takes about 8 s (pure Python, weekly). If tenants grow past about 10,000 candidates, move this to numpy in the Airflow venv.
- **Not done yet (RESEARCH.md roadmap):**
  - AIG scenario variants calibrated with this scale (§4.6);
  - F6, the Human Value-Add Index;
  - the criterion-validity study.

  These need real cohort data and a scale to calibrate against, which now exists.

## Amendment: pre-merge code review (Sprint 18)

Calibration and the validity study (ADR-013) use only fingerprints scored under the current major `SCORING_VERSION`. The filter is `services/evaluator/comparability.py`, applied in `psychometrics_repository.sessions_from_rows` before the latest fingerprint per candidate and scenario is picked.
- Minor and patch versions remain comparable; the rater facet absorbs their severity shifts.
- Fingerprints without provenance are excluded.
- Re-score older sessions (ADR-010) to bring them into the current scale.
