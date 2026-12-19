"""OpenTelemetry instrumentation for LLM calls, following the GenAI semantic conventions
(Sprint 21, RESEARCH §5.5, ADR-017).

Every real provider call made through ``LLMClient`` goes through :func:`instrument_call`:

* a ``chat {model}`` span (kind CLIENT) with ``gen_ai.*`` attributes — operation, provider,
  requested and returned model, max tokens, temperature (only when it is actually sent),
  input and output tokens, and ``error.type`` on failure;
* the two standard client metrics, ``gen_ai.client.operation.duration`` (seconds) and
  ``gen_ai.client.token.usage`` (by ``gen_ai.token.type``);
* the structured log CLAUDE.md Rule 7 requires (``latency_ms``, ``token_count``,
  ``model_version``), now also on failure.

Sub-agent turns are wrapped in an ``invoke_agent {name}`` span (:func:`agent_span`), so each
chat span sits under the persona that made it. What the call was for (Shadow judge, report,
sub-agent, AI-solo run…) is carried by :func:`llm_purpose` as ``orchid.llm.purpose``, without
changing any call signature.

**Privacy.** No message content, prompt, completion, session id or candidate id is ever put
on a span, metric or log record here: telemetry backends are often third-party services,
and candidate text is personal data. The GenAI conventions make content capture opt-in;
orchid does not offer the option.

**Export.** Only the OpenTelemetry *API* is required; without a configured SDK every call is
a no-op. :func:`configure_from_env` installs the SDK with OTLP/HTTP exporters when
``OTEL_EXPORTER_OTLP_ENDPOINT`` is set (and ``ORCHID_OTEL`` is not ``0``).

The GenAI conventions are still in *Development*; names are pinned to
``SEMCONV_SCHEMA_URL`` and checked against the installed semantic-conventions package.
"""

from __future__ import annotations

import contextvars
import os
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Literal, TypeVar

import structlog
from opentelemetry import metrics, trace
from opentelemetry.trace import SpanKind, Status, StatusCode

if TYPE_CHECKING:
    from services.evaluator.agents.llm_client import LLMResponse

logger = structlog.get_logger(__name__)

SEMCONV_SCHEMA_URL = "https://opentelemetry.io/schemas/1.45.0"
INSTRUMENTATION_NAME = "orchid.llm"
INSTRUMENTATION_VERSION = "genai-otel-1"

# gen_ai.* attribute names (GenAI semantic conventions, Development status).
OPERATION_NAME = "gen_ai.operation.name"
PROVIDER_NAME = "gen_ai.provider.name"
REQUEST_MODEL = "gen_ai.request.model"
REQUEST_MAX_TOKENS = "gen_ai.request.max_tokens"
REQUEST_TEMPERATURE = "gen_ai.request.temperature"
RESPONSE_MODEL = "gen_ai.response.model"
USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
AGENT_NAME = "gen_ai.agent.name"
AGENT_VERSION = "gen_ai.agent.version"
TOKEN_TYPE = "gen_ai.token.type"
ERROR_TYPE = "error.type"
METRIC_DURATION = "gen_ai.client.operation.duration"
METRIC_TOKEN_USAGE = "gen_ai.client.token.usage"
# orchid's own attribute (custom namespace, as the conventions require).
PURPOSE = "orchid.llm.purpose"

Provider = Literal["openai", "anthropic"]
Purpose = Literal[
    "sub_agent",
    "shadow_judge",
    "report",
    "report_review",
    "variant_review",
    "ai_solo",
    "judge_audit",
    "unspecified",
]

# Bucket boundaries recommended by the conventions.
_DURATION_BUCKETS = (
    0.01,
    0.02,
    0.04,
    0.08,
    0.16,
    0.32,
    0.64,
    1.28,
    2.56,
    5.12,
    10.24,
    20.48,
    40.96,
    81.92,
)
_TOKEN_BUCKETS = (
    1,
    4,
    16,
    64,
    256,
    1024,
    4096,
    16384,
    65536,
    262144,
    1048576,
    4194304,
    16777216,
    67108864,
)

_purpose: contextvars.ContextVar[Purpose] = contextvars.ContextVar(
    "orchid_llm_purpose", default="unspecified"
)

# Test hook: explicit providers instead of the global ones.
_tracer_provider: trace.TracerProvider | None = None
_meter_provider: metrics.MeterProvider | None = None
_instruments: tuple[metrics.Histogram, metrics.Histogram] | None = None

T = TypeVar("T")


def use_providers(
    tracer_provider: trace.TracerProvider | None, meter_provider: metrics.MeterProvider | None
) -> None:
    """Route instrumentation to explicit providers (tests); ``None`` restores the globals."""
    global _tracer_provider, _meter_provider, _instruments
    _tracer_provider, _meter_provider, _instruments = tracer_provider, meter_provider, None


def _tracer() -> trace.Tracer:
    return trace.get_tracer(
        INSTRUMENTATION_NAME,
        INSTRUMENTATION_VERSION,
        tracer_provider=_tracer_provider,
        schema_url=SEMCONV_SCHEMA_URL,
    )


def _histograms() -> tuple[metrics.Histogram, metrics.Histogram]:
    global _instruments
    if _instruments is None:
        meter = metrics.get_meter(
            INSTRUMENTATION_NAME,
            INSTRUMENTATION_VERSION,
            meter_provider=_meter_provider,
            schema_url=SEMCONV_SCHEMA_URL,
        )
        _instruments = (
            meter.create_histogram(
                METRIC_DURATION,
                unit="s",
                description="GenAI operation duration",
                explicit_bucket_boundaries_advisory=list(_DURATION_BUCKETS),
            ),
            meter.create_histogram(
                METRIC_TOKEN_USAGE,
                unit="{token}",
                description="Number of input and output tokens used",
                explicit_bucket_boundaries_advisory=list(_TOKEN_BUCKETS),
            ),
        )
    return _instruments


@contextmanager
def llm_purpose(purpose: Purpose, *, override: bool = True) -> Iterator[None]:
    """Label every LLM call made inside this block (and tasks created in it).

    With ``override=False`` an outer label wins (the judge audit runs the Shadow Agent,
    and its calls should say ``judge_audit``, not ``shadow_judge``).
    """
    if not override and _purpose.get() != "unspecified":
        yield
        return
    token = _purpose.set(purpose)
    try:
        yield
    finally:
        _purpose.reset(token)


def current_purpose() -> Purpose:
    return _purpose.get()


@contextmanager
def agent_span(name: str, version: str | None = None) -> Iterator[None]:
    """``invoke_agent {name}`` span around one sub-agent turn (kind INTERNAL: the agent runs
    in-process; its model call is the CLIENT span inside)."""
    attrs: dict[str, str] = {
        OPERATION_NAME: "invoke_agent",
        AGENT_NAME: name,
        PURPOSE: current_purpose(),
    }
    if version:
        attrs[AGENT_VERSION] = version
    with _tracer().start_as_current_span(
        f"invoke_agent {name}", kind=SpanKind.INTERNAL, attributes=attrs, record_exception=False
    ) as span:
        try:
            yield
        except BaseException as exc:
            span.set_attribute(ERROR_TYPE, type(exc).__qualname__)
            span.set_status(Status(StatusCode.ERROR))
            raise


async def instrument_call(
    *,
    provider: Provider,
    model: str,
    max_tokens: int,
    temperature: float | None,
    call: Callable[[], Awaitable[LLMResponse]],
) -> LLMResponse:
    """Run one provider call inside a GenAI span, record the metrics and the Rule 7 log.

    ``temperature`` is the value actually sent to the provider, or None when it is not
    sent (the Anthropic client never sends it).
    """
    purpose = current_purpose()
    base = {OPERATION_NAME: "chat", PROVIDER_NAME: provider, REQUEST_MODEL: model}
    attrs: dict[str, str | int | float] = {**base, REQUEST_MAX_TOKENS: max_tokens, PURPOSE: purpose}
    if temperature is not None:
        attrs[REQUEST_TEMPERATURE] = temperature
    duration_hist, token_hist = _histograms()
    t0 = time.monotonic()
    with _tracer().start_as_current_span(
        f"chat {model}", kind=SpanKind.CLIENT, attributes=attrs, record_exception=False
    ) as span:
        try:
            result = await call()
        except BaseException as exc:
            elapsed = time.monotonic() - t0
            err = type(exc).__qualname__
            span.set_attribute(ERROR_TYPE, err)
            span.set_status(Status(StatusCode.ERROR))
            duration_hist.record(elapsed, {**base, ERROR_TYPE: err})
            # The exception message may echo request content, so only its type is logged.
            logger.warning(
                "llm_call_failed",
                provider=provider,
                model_version=model,
                purpose=purpose,
                latency_ms=int(elapsed * 1000),
                error_type=err,
            )
            raise
        elapsed = time.monotonic() - t0
        span.set_attribute(RESPONSE_MODEL, result.model)
        span.set_attribute(USAGE_INPUT_TOKENS, result.prompt_tokens)
        span.set_attribute(USAGE_OUTPUT_TOKENS, result.completion_tokens)
        metric_attrs = {**base, RESPONSE_MODEL: result.model}
        duration_hist.record(elapsed, metric_attrs)
        token_hist.record(result.prompt_tokens, {**metric_attrs, TOKEN_TYPE: "input"})
        token_hist.record(result.completion_tokens, {**metric_attrs, TOKEN_TYPE: "output"})
    logger.info(
        "llm_call_completed",
        provider=provider,
        model_version=result.model,
        purpose=purpose,
        latency_ms=result.latency_ms,
        token_count=result.total_tokens,
        input_tokens=result.prompt_tokens,
        output_tokens=result.completion_tokens,
    )
    return result


async def instrument_embeddings(
    *,
    provider: Provider,
    model: str,
    batch_size: int,
    call: Callable[[], Awaitable[T]],
    input_tokens: Callable[[T], int],
) -> T:
    """``embeddings {model}`` span plus metrics for one embedding batch. Like chat calls,
    nothing about the input text is recorded — only its batch size."""
    base = {OPERATION_NAME: "embeddings", PROVIDER_NAME: provider, REQUEST_MODEL: model}
    duration_hist, token_hist = _histograms()
    t0 = time.monotonic()
    with _tracer().start_as_current_span(
        f"embeddings {model}",
        kind=SpanKind.CLIENT,
        record_exception=False,
        attributes={**base, PURPOSE: current_purpose(), "orchid.embeddings.batch_size": batch_size},
    ) as span:
        try:
            result = await call()
        except BaseException as exc:
            err = type(exc).__qualname__
            span.set_attribute(ERROR_TYPE, err)
            duration_hist.record(time.monotonic() - t0, {**base, ERROR_TYPE: err})
            logger.warning(
                "embedding_call_failed", provider=provider, model_version=model, error_type=err
            )
            raise
        tokens = input_tokens(result)
        span.set_attribute(USAGE_INPUT_TOKENS, tokens)
        duration_hist.record(time.monotonic() - t0, base)
        token_hist.record(tokens, {**base, TOKEN_TYPE: "input"})
    return result


def configure_from_env(service_name: str) -> bool:
    """Install the OpenTelemetry SDK with OTLP/HTTP exporters if an endpoint is configured.

    Returns True when exporting is on. Safe to call more than once; never raises — a
    missing SDK or exporter only logs a warning, and instrumentation stays a no-op.
    """
    if os.environ.get("ORCHID_OTEL", "1") == "0":
        return False
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False
    if isinstance(trace.get_tracer_provider(), _sdk_tracer_provider_type()):
        return True
    try:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (  # noqa: PLC0415
            OTLPMetricExporter,
        )
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # noqa: PLC0415
            OTLPSpanExporter,
        )
        from opentelemetry.sdk.metrics import MeterProvider  # noqa: PLC0415
        from opentelemetry.sdk.metrics.export import (  # noqa: PLC0415
            PeriodicExportingMetricReader,
        )
        from opentelemetry.sdk.resources import Resource  # noqa: PLC0415
        from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
        from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: PLC0415
    except ImportError:
        logger.warning("otel_sdk_missing", service=service_name)
        return False
    resource = Resource.create({"service.name": service_name, "service.namespace": "orchid"})
    tp = TracerProvider(resource=resource)
    tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tp)
    metrics.set_meter_provider(
        MeterProvider(
            resource=resource, metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())]
        )
    )
    logger.info("otel_export_enabled", service=service_name)
    return True


def _sdk_tracer_provider_type() -> type:
    try:
        from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
    except ImportError:
        return type(None)
    return TracerProvider
