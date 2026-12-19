# ADR-013: Criterion-Related Validity Study

**Status**: Accepted
**Date**: 2026-12-18

## Context

Business.md §11.4 names criterion-related validity as "the most important and most difficult" evidence for orchid. The question is whether scores taken before hire go with job performance 6–12 months after hire. Until a study is done, orchid is "theoretically grounded but scientifically unvalidated", and the selection-utility case (§12.3) rests on a hypothetical validity of 0.35.

The study needs data that orchid does not produce: post-hire outcomes from the client's HRIS. The criteria are a manager rating, whether the hire reached the ramp target, and retention at 12 months; together they make the quality-of-hire composite (§12.2). This ADR builds the machinery: ingesting those outcomes, linking them to fingerprints, computing defensible coefficients and turning them into utility. The study then runs as soon as a beta client has enough hires.

### Constraints

- **CLAUDE.md §10.** orchid makes no hire/no-hire decision. Criterion data must never feed scoring or a decision about a person.
- **Hard rule 1 / GDPR.** Criterion data is personal HR data about identifiable employees. It needs a tenant-scoped, minimal store, and erasure must purge it.
- **Small samples.** The first beta clients will have tens of hires, not hundreds, and with tiny samples every correlation is noise.
- **No numpy or scipy** in the services, as in ADR-010 and ADR-012. `statistics.NormalDist` covers the normal quantiles.

## Decision

### 1. Criterion data (`criterion_outcomes`, `POST /validity/criteria`)

- **Record contents.** Each record is one post-hire measurement of one hired candidate:
  - `measured_at` and `months_since_hire`;
  - an optional `performance_rating`, on the client's own scale (`rating_scale_min`/`max`, rescaled to 0–1);
  - optional `ramp_achieved` and `retained_12m`.
  Every record needs at least one criterion.
- **Unknown candidates.** Records for candidates the tenant never assessed are rejected and listed back to the client.
- **No read-back.** The API has no endpoint that returns a record. `DELETE /validity/criteria` withdraws all of a tenant's records.
- **Purges.** `DELETE /candidates/{id}` (GDPR erasure) removes that candidate's records. The admin tenant purge removes the whole table's rows for the tenant. That purge now derives from every tenant-scoped table: it was also missing `candidate_self_id`, `fairness_reports` and `psychometric_calibrations`. A test now fails if a new tenant table is left out.
- **Choice of record.** The study uses each candidate's latest record taken at least `min_months_since_hire` (default 6) after hire. Candidates with only earlier records are counted (`n_too_early`) and left out.

### 2. Predictors

- **Dimensions.** Each of the six dimensions is z-scored within scenario over every assessed candidate, because scenarios differ in difficulty. A candidate's value is then averaged over the scenarios they took. `insufficient_evidence` counts as missing.
- **Composite.** The composite is the MFRM θ from the tenant's latest calibration when one is usable (ADR-012), so scenario difficulty and rater severity are equated. Otherwise it is the mean of at least three dimension z-scores. `composite_source` records which one was used.

### 3. Coefficients (`services/evaluator/validity.py`, `validity-1`)

There are 7 predictors and 4 criteria, so the report holds 28 coefficients. Binary criteria give point-biserial correlations.

- **Reported values.**
  - Pearson r, with a Fisher-z 95% CI and a two-sided p-value.
  - A Holm adjustment over the whole family of 28 coefficients. Many tests on one cohort would otherwise produce "significant" dimensions by chance.
- **Operational validity**, as in personnel-selection meta-analysis:
  - **Criterion unreliability.** Performance ratings only, r / √r_yy. The default r_yy = 0.52 is the meta-analytic interrater reliability of supervisory ratings (Viswesvaran, Ones & Schmidt, 1996). Clients with two raters per employee can set their own value, or null for no correction.
  - **Range restriction.** Predictive design only: Thorndike Case II, with u = SD(all assessed) / SD(hires) for each predictor. In a predictive study the applicant pool is the tenant's own assessed candidates, so u is observed rather than assumed.
  - **Order.** Hunter–Schmidt: reliability in the restricted group first, then range. Corrected values are capped at ±0.99. The CI bounds are corrected the same way.
  - **Predictor unreliability is not corrected.** Operational use carries the same unreliability.
- **Sample-size gates.**
  - Fewer than 30 hires: the coefficient is withheld (`insufficient_data`).
  - 30–84 hires: `underpowered`. 85 hires give about 80% power for r = .30.
  - 85 or more: `reported`.
- **Construct evidence (§11.4).** The report includes the inter-dimension correlation matrix over every assessed candidate.
- **Utility (§12.3).** This is optional; the client supplies SD_y, selection ratio, tenure, hires and cost. ΔU = r · SD_y · Z̄ₓ · t · N − c · N_assessed, using the operational validity of the composite against performance (falling back to quality of hire).
  - Z̄ₓ = φ(Φ⁻¹(1 − SR)) / SR, which assumes top-down selection on a normal predictor.
  - The report gives the range implied by the CI of the validity, not just a point estimate.

### 4. Surface

- **Study design.** `PUT|GET /validity/study` (stored in `validity_studies`): predictive or concurrent, r_yy, minimum months and the utility inputs.
- **Report.** `POST /validity/analyze` and `GET /validity/report` (stored in `validity_reports`).
  - The report holds aggregates only.
  - Each report states its own caveats: correlations are not causal; validity does not transfer to other roles or tenants; a concurrent design differs in motivation and has no range correction.
- **Dashboard.** The `/validity` page.
- **No DAG.** Criterion data arrives a few times a year, so the study runs on demand.

## Consequences

**Enables**

- The §11.4 study can start the day a beta client exports its HRIS outcomes. The same code serves both predictive and concurrent designs.
- The ROI case uses an observed operational validity with its uncertainty, in place of the hypothetical 0.35.
- Clients see which dimensions carry validity in their own context. That becomes evidence for content mapping and for later weighting decisions, which would need their own ADR.

**Forecloses / costs**

- **Small samples.** For the first clients nearly every coefficient will be withheld or underpowered. That is intended: a validity figure from 20 hires would be worse than none.
- **Correction assumptions.** Case II assumes direct selection on the predictor. When hiring did not use orchid, the restriction is indirect and Case II under-corrects. Case IV (Hunter, Schmidt & Le, 2006) needs predictor reliability in the applicant pool, which the S13/S16 reliability estimates could later provide.
- **Not yet done.**
  - **Differential prediction by group** (Cleary regression with the S15 self-identification). It is the natural fairness follow-up, but it needs many more hires per group.
  - **Incremental validity** over other predictors such as interviews or cognitive tests. That needs those scores from the client.
  - **Pooling across tenants** (meta-analysis). It would need a data-sharing agreement; studies stay per tenant.
- **Data handling.** Clients must hold a lawful basis for sharing employees' post-hire data with orchid. This is part of the pending legal review of the compliance texts.

## Validation

`tests/unit/test_validity.py` simulates applicant pools with a known validity.

- **Random hiring.** Recovers r within its CI, and u ≈ 1.
- **Direct selection** (top 30% by composite). The observed r is attenuated by more than 0.15, and Case II recovers the pool validity within 0.06.
- **Rater noise** with reliability 0.5. The observed r ≈ ρ√0.5, and the correction recovers ρ.
- **Other checks.**
  - the gates fall at 29, 30 and 85 hires;
  - Holm values are never below the raw p;
  - no candidate ids appear in the report;
  - the MFRM composite is used when a calibration exists;
  - utility is checked against a hand computation.

**Mutation.** Six deliberate mutations; five were caught. They covered the Case II sign, r_yy multiplication, Holm without m − rank, inverted u, and keeping the earliest record. The sixth, Φ⁻¹(SR) instead of Φ⁻¹(1 − SR), is equivalent because φ is symmetric.

**API and purges.** `tests/unit/test_validity_api.py` covers the API: design round-trip, unknown-candidate rejection, validation, withdrawal and tenant isolation. The GDPR and tenant-purge tests cover the new table.
