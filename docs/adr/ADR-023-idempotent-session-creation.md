# ADR-023: Idempotent Session Creation and API Hardening

**Status**: Accepted
**Date**: 2026-12-21

## Context

`POST /sessions` is called by client integrations (ATS connectors) and by the orchestrator. Both retry on timeouts and network errors. Before this change a retry was a new request:

- **Duplicate sessions.** A request that succeeded but whose response was lost started a second session for the same candidate on retry. The second session holds its own timeout watchdog and shows up in the client's session list.
- **Forms used up.** With a template (ADR-022), the retry also made a second assignment. Assignment counts every form the candidate has a session on as taken, so a later retake has one fewer form to draw from. It also adds one to that form's exposure count.
- **No limits on session routes.** The per-tenant rate limiter covered most routers but not `/sessions`, the most called one. `limit` on the session list had no upper bound.
- **No indexes.** Only primary keys existed. The session list, the per-candidate history and the global exposure count (read on every template start) scanned whole tables.

### Constraints

- Callers that send no key must see no change.
- The orchestrator's service calls must not be rate-limited: a busy tenant must not block session teardown.
- Stored responses name the candidate, so they fall under the GDPR and tenant purges.

## Decision

### 1. `Idempotency-Key` on `POST /sessions` (`services/api/idempotency.py`)

The client may send an `Idempotency-Key` header: 1–255 printable ASCII characters, scoped to the tenant. A new table `idempotency_keys` (primary key `(tenant_id, idem_key)`) stores, per key, a SHA-256 of the request body, the candidate id, and the response once there is one.

| Situation | Answer |
|---|---|
| First request with the key | Runs normally; the response is stored |
| Same key, same body, finished | The stored response, 201, header `Idempotent-Replayed: true`. No new session or assignment |
| Same key, same body, still running | 409, `Retry-After: 1` |
| Same key, different body | 422 |
| Malformed key | 422 |
| Key store unreachable | 503, `Retry-After: 5`. No session is created |

The claim is one `INSERT … ON CONFLICT DO NOTHING RETURNING`. Of any number of concurrent requests with one key, exactly one wins.

**Errors are not stored.** A request that fails (403, 404, 409 no eligible form, any exception) releases its key. The client can retry with the same key once the cause is gone, for example once a form becomes eligible. Storing errors would pin a transient 409 for a day.

**Expiry.** Keys expire after 24 hours. Every claim first deletes expired keys of all tenants, using an index on `created_at`, so the table does not grow without bound and no scheduled job is needed. A claim with no response after 5 minutes belongs to a request that died (process crash) and is taken over. `POST /sessions` takes milliseconds, so a live request is never taken over.

**Store outage.** When the request carries a key, orchid refuses rather than creating a session it could not recognise on retry. Requests without a key keep the existing best-effort persistence.

### 2. Rate limits and bounds on session routes

Tenant calls to `POST /sessions`, `GET /sessions`, `GET /sessions/{id}`, `GET /sessions/{id}/events`, `GET /sessions/{id}/fingerprint` and `DELETE /sessions/{id}` now count against the per-tenant limit (100 per minute). Service-key calls do not. `GET /sessions` takes `limit` 1–200 and `offset` ≥ 0. `events` takes `limit` 1–500.

### 3. Indexes

`init_db` creates them after the tables, all `IF NOT EXISTS`:

- `sessions`: `(tenant_id, started_at DESC)`, `(tenant_id, candidate_id)`, `(scenario_id)`.
- `form_assignments`: unique `(session_id)`, and `(tenant_id, candidate_id)`.
- `fingerprints (tenant_id)` and `candidates (tenant_id)`.
- Latest-report lookups: `fairness_reports (tenant_id, scenario_id, generated_at DESC)`, `psychometric_calibrations (tenant_id, generated_at DESC)`, `validity_reports (tenant_id, generated_at DESC)`.
- `idempotency_keys (created_at)` for the expiry sweep.

The unique index on `form_assignments (session_id)` encodes one assignment per session. Sprint 26 code always writes a new session id, so existing data cannot violate it.

### 4. Purges

The tenant purge includes `idempotency_keys`. The candidate (GDPR) purge deletes the candidate's keys.

### 5. The orchestrator sends a key and retries (Sprint 29)

`ScenarioEngine.provision` and `provision_from_template` send an `Idempotency-Key` on every `POST /sessions` and retry with that same key:

- Retried: network errors and timeouts, 502/503/504, and 409 with `Retry-After` (the first request with the key is still running). At most 4 attempts. The wait honours `Retry-After`, capped at 10 seconds; otherwise it is 0.5, 1 and 2 seconds.
- Not retried: any other 4xx, including 409 without `Retry-After` (no eligible form), because a retry cannot change the answer.

The key is the caller's when given. The Airflow task `provision_session` derives it from the DAG run id (`airflow:orchid_scenario_provision:<run_id>`), so a retried or cleared task gets the session its first try created. Without a caller key, the engine makes one per call, which still covers its own retries.

The same task now accepts `template_id` (and `field_test`) instead of `scenario_id`, so the DAG can start template sessions (ADR-022).

## Consequences

**Enables**

- Clients and the orchestrator can retry `POST /sessions` safely, and a retry never costs the candidate a form.
- Session routes are protected from one tenant flooding the API.
- The queries behind the session list, retakes and exposure counts use indexes.

**Costs and limits**

- **Opt-in.** Callers that send no key keep the old behaviour, duplicates included. The orchestrator always sends one (§5).
- **Lost completion.** If storing the response fails after the session was created, a retry within 5 minutes gets 409. After that it starts a new session. The failure is logged (`idempotency_complete_failed`).
- **Single-process limiter.** The rate limiter is still in memory per process, as before. Several API replicas each allow 100 per minute.
- **Index build on startup.** On a large existing table, the first `CREATE INDEX` locks writes for the duration of the build. Run the statements by hand with `CONCURRENTLY` beforehand on such a database.

## Validation

- `tests/unit/test_idempotency_api.py` (22 tests) drives the endpoint with an in-memory store: replay, one form used per template retry, keys scoped per tenant, mismatch, in-progress, malformed keys, store outage, release after a failure and a later retry, lost completion, request hash, rate limits for tenants but not the orchestrator, pagination bounds, purge coverage.
- `tests/integration/test_idempotency_pg.py` (5 tests) runs the SQL on PostgreSQL 15: the DDL and indexes apply twice, eight concurrent claims produce exactly one winner, the full lifecycle, expiry and abandoned claims, and an end-to-end retry that leaves one row in `sessions`. It is skipped unless `ORCHID_TEST_PG_URL` is set, so CI does not run it.
- 18 deliberate mutations caught. The five in the SQL are caught only by the PostgreSQL tests.
- `tests/unit/test_engine_idempotency.py` (18 tests) covers §5: one key across retries, which failures are retried, the attempt bound and the waits, the Airflow key, template routing, and the real engine against the real router with the first response lost after the server committed, which leaves one session. 15 deliberate mutations caught.
