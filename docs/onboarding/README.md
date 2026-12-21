# orchid — Beta Onboarding Guide

> Cognitive Blueprint Platform · Beta v0.1 · Confidential

---

## What you're integrating

orchid runs a structured technical assessment where your engineering candidates solve a real operational problem alongside three AI sub-agents. You receive an **Orchestration Fingerprint** — a scored profile of how the candidate thinks, delegates, and recovers under pressure. Not code output. Leadership signal.

---

## Prerequisites

- orchid API credentials (tenant ID + API key — provided by your account contact)
- Webhook endpoint reachable from the internet (HTTPS)
- 60 minutes of uninterrupted candidate time per session

---

## Step 1 — Obtain your API key

Your account contact provides two values:

```
ORCHID_TENANT_ID=tenant-<your-company>-<6-char-hex>
ORCHID_API_KEY=orchid_<48-char-hex>
```

Exchange your API key for a JWT:

```bash
curl -X POST https://api.orchid.example.com/auth/token \
  -H "Content-Type: application/json" \
  -d '{"api_key": "orchid_<your-key>"}'
```

Response:

```json
{ "access_token": "eyJ...", "expires_in": 604800 }
```

Store the `access_token` — all subsequent requests use it as `Authorization: Bearer <token>` plus `X-Tenant-ID: <your-tenant-id>`.

---

## Step 2 — Register a candidate

```bash
curl -X POST https://api.orchid.example.com/candidates \
  -H "Authorization: Bearer $TOKEN" \
  -H "X-Tenant-ID: $TENANT_ID" \
  -H "Content-Type: application/json" \
  -d '{"email": "alice@example.com", "name": "Alice Chen"}'
```

Response:

```json
{
  "candidate_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
  "tenant_id": "tenant-apex-capital-beta",
  "email": "alice@example.com",
  "name": "Alice Chen",
  "created_at": "2024-01-15T10:00:00+00:00"
}
```

---

## Step 3 — Register a webhook

orchid POSTs the finished fingerprint to your endpoint within ~90 seconds of session completion.

```bash
curl -X POST https://api.orchid.example.com/webhooks \
  -H "Authorization: Bearer $TOKEN" \
  -H "X-Tenant-ID: $TENANT_ID" \
  -H "Content-Type: application/json" \
  -d '{"url": "https://your-ats.example.com/orchid-webhook"}'
```

Your endpoint receives a POST with this body:

```json
{
  "session_id": "...",
  "candidate_id": "...",
  "scenario_id": "corrupted-warehouse-v1",
  "scores": {
    "efficiency_ratio": 0.82,
    "trust_calibration": 0.75,
    "correction_velocity": 0.91,
    "decomposition_score": 0.68,
    "chaos_resilience": 0.54
  },
  "style_cluster": "architect",
  "reasoning_trace": ["...", "..."],
  "benchmark_delta": 0.12,
  "report_markdown": "## Assessment Report\n\n..."
}
```

Respond with HTTP 200 within 5 seconds. orchid retries 3× with exponential backoff on non-200 responses.

---

## Step 4 — Provision a session

```bash
curl -X POST https://api.orchid.example.com/sessions \
  -H "Authorization: Bearer $TOKEN" \
  -H "X-Tenant-ID: $TENANT_ID" \
  -H "Content-Type: application/json" \
  -d '{
    "candidate_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
    "scenario_id": "corrupted-warehouse-v1"
  }'
```

Response:

```json
{
  "session_id": "a1b2c3d4-...",
  "state": "active",
  "started_at": "2024-01-15T10:05:00+00:00"
}
```

Send the candidate the sandbox URL:

```
https://sandbox.orchid.example.com/session/<session_id>
```

The candidate works in an isolated VS Code environment with a broken database, a misconfigured Kafka pipeline, and three AI sub-agents (DELTA, NOVA, ECHO) they can consult. The session auto-terminates after 60 minutes.

---

## Step 5 — Retrieve the fingerprint

After your webhook fires (or after polling), retrieve the full fingerprint:

```bash
curl https://api.orchid.example.com/sessions/$SESSION_ID/fingerprint \
  -H "Authorization: Bearer $TOKEN" \
  -H "X-Tenant-ID: $TENANT_ID"
```

Returns 404 until the Airflow assembly DAG completes (~90s post-session).

---

## Step 6 — View in the dashboard

Open `https://dashboard.orchid.example.com` and log in with your JWT. Navigate to **Sessions** to see all sessions for your tenant. Click any row to open the full **Cognitive Blueprint** — radar chart, efficiency gauge, interaction graph, and reasoning trace.

To compare two candidates side-by-side:

```
https://dashboard.orchid.example.com/sessions/compare?a=<session_id_A>&b=<session_id_B>
```

---

## Score interpretation

| Score | What it measures | What high means |
|---|---|---|
| **Efficiency Ratio** | Did the human+AI team beat the AI alone? Incident resolved first, then time, against 20+ AI-solo runs | The team beat most AI-solo runs (0.5 = on par) |
| **Trust Calibration** | Discernment: catching the agents' real errors without questioning correct output | Verifies output without micromanaging |
| **Correction Velocity** | Speed of catching agent errors; errors never caught count against it | Detects errors quickly; does not let them propagate |
| **Decomposition Score** | Quality of task breakdown to sub-agents | Gives agents context-rich, specific instructions |
| **Chaos Resilience** | After the injected fault: diagnosed from evidence (how fast), repaired, verified | Stays methodical under surprise system failures |
| **Verification** | How often the candidate checked agent answers and their own changes before moving on | Checks before acting, without being asked to |

No score is pass/fail. orchid surfaces signal — your team makes the hire decision.

### Uncertainty and missing scores (scoring v2.0.0)

- **A score can be `null`.** This means the session did not produce enough evidence for that dimension, for example a scenario without a recorded AI-solo baseline, or a session where the candidate never reached one of the scripted agent errors. `null` means *unknown*, never *zero*. **If your integration averages or sums scores, skip `null` values.** This is a change from earlier versions, which reported 0.5 in these cases.
- **Every score has an interval.** `score_details.<dimension>.ci_low` / `ci_high` give a 90% range. When two candidates' ranges overlap on a dimension, treat them as indistinguishable on it.
- **Scenario v2 trust profile.** On v2 scenarios the sub-agents make the same scripted errors for every candidate, so Trust Calibration reports both *discernment* (were real errors caught?) and *tendency* (over-trusting vs over-skeptical). v1 scenarios are scored with the earlier method and are marked `legacy_*` in `score_details.<dimension>.method`.

### How reliable is the Shadow Agent? (scoring 2.1.0)

Decomposition Score is rated by an LLM (the Shadow Agent), so orchid measures how consistent that rating is instead of assuming it:

- **Per session:** the Shadow Agent rates every session several times (5 by default) and uses the median. `judge_reliability.alpha_ordinal` is the agreement between those ratings (Krippendorff's α). The `band` reads: `high` (α ≥ 0.80, decision-grade), `adequate` (≥ 0.667, exploratory only), `low` or `unknown` (treat Decomposition as tentative for that session). The same values appear in `score_details.decomposition_score.details`.
- **Against your experts:** in the dashboard's **Calibration** page, two or more of your senior engineers rate 30 fixed candidate prompts on the same rubric. orchid reports how much they agree with each other and how closely the Shadow Agent matches them. Use a pseudonym such as `sme-01` as the rater ID; emails are rejected. API: `GET /calibration/v1/items`, `PUT /calibration/v1/ratings`, `GET /calibration/v1/report`.

### Outcome, verification and strategy (scoring 3.0.0)

- **Six dimensions.** `scores.verification` is new. Fingerprints assembled before 3.0.0 do not have it; treat it as missing, not as zero.
- **Efficiency now asks "did the team beat the AI alone?"** On v2 scenarios the sandbox runs a few read-only checks when the session ends (are events flowing again? is the consumer back up?). They describe whether the *incident* was resolved, never whether the candidate's code is good. Each AI-solo run is compared with the candidate: more checks passed wins, then the faster side. Until a scenario has at least 20 recorded AI-solo runs, Efficiency is `null` for it. v1 sessions keep the earlier ratio, marked `legacy_*`.
- **Chaos Resilience no longer rewards volume.** Actions after the fault are decoded into phases (orient, diagnose, repair, verify). Questions to the agents alone never count as a diagnosis; a stream of panicked prompts scores 0.
- **Strategy map.** `strategy_map` shows how the candidate moved through those phases over the whole session; the dashboard draws it as a timeline with the chaos fault marked. Its model parameters are expert-set (version `incident-hmm-1`) until beta data allows fitting them.
- **Terminal commands are recorded.** The sandbox records each shell command line and its exit status (never its output) as `CODE_EXECUTED`. Tell candidates this in your assessment notice.

---

## Compliance and candidate feedback (Sprint 15)

orchid never makes or recommends a hiring decision. These tools help your legal team and your candidates; they do not replace an independent bias audit or legal advice.

- **Voluntary self-identification.** If you collect candidates' sex and race/ethnicity for adverse-impact monitoring, send it with `PUT /candidates/{id}/self-identification` (`{"sex": "female", "race_ethnicity": "asian"}`; `decline` is the default). It is stored apart from scoring, never used to assess anyone, and cannot be read back per candidate: it only appears as aggregate statistics.
- **Fairness report.** `POST /compliance/fairness/{scenario_id}/run` (or the weekly monitor) computes, per dimension, the LL144-style *scoring rate* (share of a group above the overall median) and impact ratio for sex, race/ethnicity and their intersection, with intervals and exact tests. It also checks whether any scripted agent error is harder to catch for one group at equal skill (DIF). Below 200 candidates per scenario the report is marked **exploratory**; most ratios will read *unstable*. That is expected, not a pass or a fail.
- **Compliance Pack.** `GET /compliance/pack/{scenario_id}` (or `?format=markdown`, or the dashboard's **Compliance** page) bundles the bias-audit data for your independent auditor, the scoring model card, an EU AI Act Annex IV outline (sections marked for you to complete), and a candidate notice template. Have counsel confirm the notice wording and timing; for NYC, LL144 notice is due 10 business days before use.
- **Candidate report.** `GET /sessions/{id}/candidate-report` (or **Candidate report** on the fingerprint page) is written for the candidate: one observation and one suggestion per dimension, fixed-threshold bands, no scores, no comparison with others, no hiring signal, and no details that would give away the scenario. You decide whether and when to release it.
- **Recorded LLM calls.** Every sub-agent reply in a session is recorded so an audit can reproduce exactly what the candidate saw, and sessions can be re-scored without new model calls. These recordings contain the candidate's prompts and are deleted with the candidate.

---

## Calibrated measurement and profiles (Sprint 16)

Once you have candidates, orchid can calibrate your cohort. The calibration runs weekly, or on demand with `POST /psychometrics/calibrate`.

- **One scale across scenarios and judge versions.** A many-facet Rasch model estimates three things:
  - how hard each scenario version is;
  - how hard each dimension is;
  - how severe each Shadow Agent model is.

  `GET /sessions/{id}/measurement` then places a session on that scale. It returns θ in logits, its uncertainty and a percentile. The same behaviour on a harder scenario places a candidate higher.
- **Data-driven profiles.** Each scenario version gets latent profiles. A session's membership is soft, for example 72% in profile 1. The labels describe the profile means.
- **Sample size.** Below 50 candidates nothing is fitted. Below 200 per scenario, every number is marked `exploratory`.
- **Equating across scenarios.** Cross-scenario comparisons are strongest when some candidates take more than one scenario. Otherwise the report says it assumes comparable candidate pools.
- **What measures are not.** Measures sit next to the six scores and never replace them. They are not a hiring recommendation. The calibration stores aggregates only.

See ADR-012 and the `/measurement` page in the dashboard.

## Criterion validity study (Sprint 17)

Do orchid scores, taken before hire, go with how your hires perform later? You can answer that with your own data.

1. **Set the design** with `PUT /validity/study`, or on the `/validity` page.
   - `predictive`: candidates were assessed before hire and hired regardless of their orchid scores. This is the gold standard.
   - `concurrent`: current employees took the assessment.
2. **Upload post-hire outcomes** from your HRIS with `POST /validity/criteria`. Each record holds:
   - `candidate_id`, `measured_at` and `months_since_hire`;
   - any of `performance_rating` (on your own scale), `ramp_achieved` and `retained_12m`.
   Records for candidates you never assessed are rejected.
3. **Run the study** with `POST /validity/analyze`. For each dimension and the composite you get:
   - the correlation with each criterion, with a 95% CI and a Holm-adjusted p-value;
   - the operational validity, corrected for rating unreliability and, in a predictive design, for range restriction.
   An optional selection-utility estimate is included if you supplied its inputs.

**What to expect**
- **Sample size.** Fewer than 30 hires: no coefficient is shown. Fewer than 85: results are marked underpowered.
- **What the study is.** It studies the instrument in your organisation and never scores a person. Criterion data is never used in scoring and cannot be read back through the API.
- **Deletion.** `DELETE /validity/criteria` withdraws all of it, and deleting a candidate removes theirs.

See ADR-013.

## Scenario variants (Sprint 18)

orchid can generate variants of a scenario from a template (`data/scenarios/templates/`). There are two kinds of variable:

- **Domain packs.** These rename the schema, for example to logistics, streaming or hospitality.
- **Difficulty variables.** These change when the chaos fault lands, which scripted agent mistakes are active, and how late they fire.

Generation is deterministic and makes no LLM calls:

```bash
# Preview: generate 4 variants and run QA, without writing anything
python -m services.orchestrator.aig generate --template corrupted_warehouse --n 4
# Publish the variants that pass QA, then rebuild the sandbox image
python -m services.orchestrator.aig generate --template corrupted_warehouse --n 4 --write
```

**QA.** Every variant passes automatic checks before it can be published:
- names are consistent everywhere;
- each agent mistake is still a mistake;
- the seed database builds;
- the chaos fault is timed sensibly;
- no sensitive terms are introduced.

**A published variant:**
- is a new, immutable scenario version, run with its own `scenario_id`;
- needs its own AI-solo runs before Efficiency is scored;
- gets a difficulty on the calibrated scale once candidates take it.

The `/measurement` page shows which variants are **parallel forms** of the original, and what makes a variant harder. See ADR-014.

## GDPR / data deletion

To purge a candidate's data across all orchid stores (Postgres, fingerprint cache):

```bash
curl -X DELETE https://api.orchid.example.com/candidates/$CANDIDATE_ID \
  -H "Authorization: Bearer $TOKEN" \
  -H "X-Tenant-ID: $TENANT_ID"
```

Returns 204 on success. All sessions, fingerprints, recorded LLM calls, self-identification and post-hire criterion records for that candidate are removed. Calibration Studio ratings are not candidate data: they are stored under the rater pseudonym and are removed only when the whole tenant is purged.

---

## Rate limits

- 100 requests / 60 seconds per tenant
- HTTP 429 when exceeded — retry after 60 seconds

---

## Available scenarios

```bash
curl https://api.orchid.example.com/scenarios \
  -H "Authorization: Bearer $TOKEN" \
  -H "X-Tenant-ID: $TENANT_ID"
```

| Scenario ID | Name | Chaos component |
|---|---|---|
| `corrupted-warehouse-v1` | The Corrupted Warehouse | Kafka consumer killed at 15 min |
| `silent-pipeline-v1` | The Silent Pipeline | Schema column dropped at 20 min |

---

## Support

For integration issues or to request a sandbox demo session, contact your account contact or open an issue at the private client GitHub repository.
