# API overview

> Technical reference for [orchid · Agentic Orchestration Fingerprint](../README.md).

## API overview

All endpoints require `Authorization: Bearer <JWT>` and `X-Tenant-ID: <tenant>` headers unless noted.

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/sessions` | List sessions for the calling tenant |
| `POST` | `/sessions` | Provision a new assessment session (a fixed `scenario_id`, or a `template_id` whose form orchid assigns). Send `Idempotency-Key` to make retries safe |
| `GET` | `/sessions/{id}` | Session status and state |
| `DELETE` | `/sessions/{id}` | End a session |
| `GET` | `/sessions/{id}/fingerprint` | Assembled OrchestraFingerprint (cached 1h) |
| `GET` | `/sessions/{id}/assignment` | How the session's form was assigned (eligibility, band, seed) |
| `GET` | `/assignment/templates/{id}/pool` | Forms a candidate could be assigned and why others are excluded |
| `POST` | `/candidates` | Register a candidate |
| `DELETE` | `/candidates/{id}` | GDPR purge — cascades to all data stores |
| `POST` | `/webhooks` | Register a webhook URL for fingerprint delivery |
| `GET` | `/scenarios` | List available assessment scenarios |
| `GET` | `/admin/tenants` | List all tenants *(admin key required)* |
| `POST` | `/admin/seed` | Generate synthetic data *(admin key required)* |
| `DELETE` | `/admin/tenants/{id}` | Purge all tenant data *(admin key required)* |
| `GET` | `/admin/sessions/{id}/cost` | Estimated LLM cost *(admin key required)* |

Full OpenAPI spec: `docs/api/openapi.yaml` · Postman collection: `docs/api/postman_collection.json`
