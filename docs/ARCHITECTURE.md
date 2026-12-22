# Architecture

> Technical reference for [orchid · Agentic Orchestration Fingerprint](../README.md).

## Tech stack

| Layer | Technology | Purpose |
|---|---|---|
| Candidate sandbox | Docker + code-server | Isolated VS Code environment with broken scenario |
| Telemetry bus | Apache Kafka | Real-time event streaming (8 event types) |
| Orchestration | Apache Airflow | Scenario lifecycle, chaos injection, fingerprint assembly |
| Vector store | Qdrant | Embedding storage and benchmark similarity search |
| Graph store | Neo4j | Candidate–agent interaction graph |
| Evaluator API | FastAPI | Shadow Agent, scoring, embedding comparison |
| Multi-tenant API | FastAPI + JWT | External hiring platform integration |
| Dashboard | Next.js 14 (App Router) | Cognitive Blueprint visualization |
| Shadow Agent LLM | Claude (Anthropic SDK) | Session analysis, reasoning trace, report generation |
| Sub-agent LLM | GPT-4o | Three candidate-facing agents with distinct personas |
| Embeddings | OpenAI text-embedding-3-large | Prompt vectorization and benchmark comparison |
| Database | PostgreSQL (asyncpg) | Multi-tenant session and candidate storage |

## Project structure

```
orchid/
├── services/
│   ├── api/           FastAPI multi-tenant REST API (JWT auth, webhooks, admin)
│   ├── evaluator/     Shadow Agent + scoring + embedding pipeline
│   ├── telemetry/     Kafka producers and consumers
│   ├── orchestrator/  Airflow DAG business logic
│   ├── sandbox/       Dockerized VS Code candidate environment
│   └── dashboard/     Next.js 14 Cognitive Blueprint Dashboard
├── infra/
│   ├── docker/        Compose files per service
│   ├── kafka/         Topic definitions and schema registry
│   ├── airflow/       DAG definitions
│   └── qdrant/        Collection configs
├── data/
│   ├── synthetic/     Synthetic fixtures: seed_generator.py, demo/ tenant, golden/ regression sessions
│   ├── scenarios/     Dirty DB seeds, broken configs, agent personas
│   └── benchmarks/    Senior engineer embedding reference profiles
├── tests/
│   ├── unit/          1166 tests — pure logic, no infrastructure
│   ├── integration/   testcontainers-based Kafka + Qdrant tests
│   └── eval/          LLM evaluation harness on synthetic corpus
└── docs/
    ├── adr/           Architecture Decision Records (ADR-001 through ADR-023)
    ├── screenshots/   Dashboard screenshots used in this README
    ├── api/           OpenAPI spec + Postman collection
    └── onboarding/    Beta client integration guide
```

## Architecture decisions

| ADR | Decision |
|---|---|
| [ADR-001](adr/ADR-001-qdrant-over-pgvector.md) | Qdrant over pgvector for embedding storage |
| [ADR-002](adr/ADR-002-claude-for-shadow-agent.md) | Claude for Shadow Agent over GPT-4o |
| [ADR-003](adr/ADR-003-code-server-sandbox.md) | code-server over custom sandbox implementation |
| [ADR-004](adr/ADR-004-telemetry-schema-versioning.md) | Telemetry event schema versioning strategy |
| [ADR-005](adr/ADR-005-scripted-agent-fault-injection.md) | Scripted, labelled agent fault injection (scenario v2+) |
| [ADR-006](adr/ADR-006-scoring-v2-evidence-and-uncertainty.md) | Scoring v2.0.0: signal detection, survival analysis, explicit uncertainty |
| [ADR-007](adr/ADR-007-shadow-agent-reliability-protocol.md) | Shadow Agent reliability: k-sample self-consistency, BARS rubric, judge audit, Calibration Studio |
| [ADR-008](adr/ADR-008-evidence-centered-design.md) | Evidence-Centered Design: competency, evidence and task models |
| [ADR-009](adr/ADR-009-outcome-and-process-scoring.md) | Scoring 3.0.0: outcome checks, AI-solo distribution, Verification, incident HMM |
| [ADR-010](adr/ADR-010-compliance-fairness-and-replay.md) | Fairness monitor, Compliance Pack, candidate report, LLM record/replay |
| [ADR-011](adr/ADR-011-airflow-runtime-and-docker-access.md) | Airflow runs orchid in its own venv; Docker only through a restricted socket proxy |
| [ADR-012](adr/ADR-012-psychometric-calibration.md) | Many-facet Rasch scale (scenario/rater equating) and latent profiles, gated by sample size |
| [ADR-013](adr/ADR-013-criterion-validity-study.md) | Criterion-validity study: post-hire outcomes, corrected validity coefficients, selection utility |
| [ADR-014](adr/ADR-014-automatic-scenario-variants.md) | Automatic scenario variants: templates, deterministic generation, QA gate, parallel forms and LLTM difficulty |
| [ADR-015](adr/ADR-015-explainability.md) | Explainability: evidence-grounded reports and Shapley attribution |
| [ADR-016](adr/ADR-016-interview-companion.md) | Interview Companion: deterministic, session-anchored interview guide |
| [ADR-017](adr/ADR-017-genai-opentelemetry.md) | OpenTelemetry GenAI instrumentation of every LLM call |
| [ADR-018](adr/ADR-018-golden-session-regression.md) | Golden-session scoring regression suite: designed behaviours, orderings, versioned snapshot |
| [ADR-019](adr/ADR-019-silent-pipeline-variants.md) | Silent Pipeline variant template: identifier kinds, plural mistakes, outcome-reference QA |
| [ADR-020](adr/ADR-020-verified-blind-repair.md) | Scoring 3.1.0: a repair without diagnosis earns chaos-resilience credit only once verified |
| [ADR-021](adr/ADR-021-pairwise-judge-audit.md) | Pairwise (Bradley–Terry) audit of the Shadow Agent against the rubric's own anchors |
| [ADR-022](adr/ADR-022-variant-assignment.md) | Randomized, exposure-balanced assignment of scenario forms to candidates |
| [ADR-023](adr/ADR-023-idempotent-session-creation.md) | Idempotent session creation, rate limits on session routes, database indexes |

## Design system

All UI decisions — colors, typography, component patterns — are governed by the internal OPB brand guide. The dashboard implements the **OPB Design System**: Fraunces (display) + Plus Jakarta Sans (body), `#003366` primary, `#C8982A` gold.
