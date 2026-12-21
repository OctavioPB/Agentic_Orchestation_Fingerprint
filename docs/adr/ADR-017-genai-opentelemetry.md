# ADR-017: OpenTelemetry GenAI instrumentation of LLM calls

**Status**: Accepted
**Date**: 2026-12-18

## Context

CLAUDE.md Rule 7 requires every LLM call to emit `latency_ms`, `token_count` and `model_version`. Until now, each provider client wrote its own structlog line. That approach had four problems:

- the line used the key `model` rather than `model_version`;
- failed calls emitted nothing;
- nothing said what a call was for (a Shadow Agent sample, the report, a sub-agent turn, an AI-solo run);
- the data stayed in orchid's logs, while enterprise customers increasingly expect AI workloads in their own observability stack (Datadog, Honeycomb, Grafana, Langfuse), described with the OpenTelemetry GenAI semantic conventions (RESEARCH §5.5).

Those conventions, including agent spans, are still in *Development*, so their names can change.

orchid's prompts and completions contain candidate text, which is personal data. Observability backends are often third-party services.

## Decision

1. **One instrumentation point.** `services/evaluator/agents/genai_telemetry.py`. Both `OpenAILLMClient` and `AnthropicLLMClient` run each provider call through `instrument_call`. Business logic is unchanged. Cassette replays are not provider calls, so they emit nothing.
2. **Spans.**
   - Each call is a `chat {model}` span (kind CLIENT). It carries:
     - `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model` and `gen_ai.request.max_tokens`;
     - `gen_ai.request.temperature`, only when it is actually sent (never for Anthropic);
     - `gen_ai.response.model`, `gen_ai.usage.input_tokens` and `gen_ai.usage.output_tokens`;
     - `error.type` and ERROR status on failure.
   - Each embedding batch (`OpenAIEmbeddingClient`, which calls the SDK directly rather than going through `LLMClient`) is an `embeddings {model}` span. It carries input tokens and the batch size, never the text.
   - Each sub-agent turn is wrapped in `invoke_agent {DELTA|NOVA|ECHO}` (kind INTERNAL, because the agent runs in-process). It carries `gen_ai.agent.name` and `gen_ai.agent.version` (the persona version). The chat span is its child.
3. **Metrics.**
   - `gen_ai.client.operation.duration` (s), with `error.type` on failures.
   - `gen_ai.client.token.usage` (`{token}`), split by `gen_ai.token.type`.
   - Both use the bucket boundaries the conventions recommend.
4. **Purpose.** A context variable sets `orchid.llm.purpose` (a custom namespace, as the conventions require). The values are `sub_agent`, `shadow_judge`, `report`, `report_review`, `variant_review`, `ai_solo`, `judge_audit` and `unspecified`. An inner `override=False` lets the judge audit keep its own label when it runs the Shadow Agent. The value reaches tasks created by `asyncio.gather`.
5. **Privacy.**
   - No message content, prompt, completion, session id or candidate id is ever put on a span, metric or log record. The conventions make content capture opt-in; orchid does not offer the option.
   - Exceptions are recorded by type only, never as span events, because their messages can echo the request.
6. **Rule 7 log.** `llm_call_completed` now uses `model_version` and adds `purpose`, `input_tokens` and `output_tokens`. A new `llm_call_failed` records the error type and latency.
7. **Export is opt-in.**
   - Only the OpenTelemetry API is on the call path; without an SDK every call is a no-op.
   - `configure_from_env(service)` installs the SDK with OTLP/HTTP exporters only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set and `ORCHID_OTEL` is not `0`. The standard `OTEL_EXPORTER_OTLP_*` variables apply.
   - It is called by the API lifespan, the Airflow task runner (one short-lived process per task; the SDK flushes at exit) and the judge-audit CLI.
8. **Pinned names.** The scope schema URL is `https://opentelemetry.io/schemas/1.45.0`. A test checks every attribute and metric name against the installed `opentelemetry-semantic-conventions` package, so a rename shows up as a test failure on upgrade.

## Consequences

- LLM latency, token use and errors, per model, provider, purpose and persona, can go to any OTLP backend with no code change. The Rule 7 log is now complete and also covers failures.
- **Deploy:** `opentelemetry-api`, `-sdk` and `-exporter-otlp-proto-http` are now requirements of the evaluator and the API. The `orchid-airflow` image must be rebuilt, because its task runner imports the instrumentation.
- Cost in dollars is not computed: prices change, and backends derive it from tokens and model.
- Because no session id is attached, a trace cannot be tied to a candidate. Debugging one session still goes through orchid's own logs and cassettes.
- The GenAI conventions may rename attributes before they stabilise. The pinned schema URL and the name test make such a change visible.
- **Not done:**
  - spans for Kafka, HTTP or database calls (auto-instrumentation can be added separately);
  - a collector in `docker-compose.yml`.
