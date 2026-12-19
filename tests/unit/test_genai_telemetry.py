"""OpenTelemetry GenAI instrumentation of LLM calls (Sprint 21, ADR-017)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from services.evaluator.agents import genai_telemetry as gt
from services.evaluator.agents.llm_client import AnthropicLLMClient, OpenAILLMClient
from services.evaluator.agents.sub_agent import SubAgent
from services.telemetry.models import AgentName

SECRET = "candidate typed: my password is hunter2"


@pytest.fixture
def otel():  # type: ignore[no-untyped-def]
    spans = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(spans))
    reader = InMemoryMetricReader()
    gt.use_providers(tp, MeterProvider(metric_readers=[reader]))
    yield SimpleNamespace(spans=spans, reader=reader)
    gt.use_providers(None, None)


def _metric_points(reader: InMemoryMetricReader) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    data = reader.get_metrics_data()
    for rm in data.resource_metrics if data else []:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                out.setdefault(m.name, []).extend(m.data.data_points)
    return out


# --- fake provider SDKs -------------------------------------------------------------


class _FakeOpenAI:
    def __init__(self, fail: Exception | None = None) -> None:
        self.fail = fail
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kw: Any) -> Any:
        if self.fail:
            raise self.fail
        return SimpleNamespace(
            model="gpt-4o-2024-08-06",
            choices=[SimpleNamespace(message=SimpleNamespace(content=f"echo {SECRET}"))],
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30),
        )


class _FakeAnthropic:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kw: Any) -> Any:
        self.kwargs = kw
        return SimpleNamespace(
            model="claude-sonnet-4-6",
            content=[SimpleNamespace(text="ok")],
            usage=SimpleNamespace(input_tokens=50, output_tokens=7),
        )


def _openai(fail: Exception | None = None) -> OpenAILLMClient:
    client = OpenAILLMClient.__new__(OpenAILLMClient)
    client._client = _FakeOpenAI(fail)  # type: ignore[assignment]  # noqa: SLF001
    return client


def _anthropic() -> tuple[AnthropicLLMClient, _FakeAnthropic]:
    client = AnthropicLLMClient.__new__(AnthropicLLMClient)
    fake = _FakeAnthropic()
    client._client = fake  # type: ignore[assignment]  # noqa: SLF001
    return client, fake


MESSAGES = [{"role": "system", "content": "persona"}, {"role": "user", "content": SECRET}]


# --- spans ---------------------------------------------------------------------------


def test_openai_call_emits_a_genai_client_span(otel) -> None:  # type: ignore[no-untyped-def]
    resp = asyncio.run(
        _openai().acomplete(MESSAGES, model="gpt-4o", max_tokens=256, temperature=0.2)
    )
    assert resp.prompt_tokens == 120
    (span,) = otel.spans.get_finished_spans()
    assert span.name == "chat gpt-4o"
    assert span.kind is SpanKind.CLIENT
    assert dict(span.attributes) == {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "openai",
        "gen_ai.request.model": "gpt-4o",
        "gen_ai.request.max_tokens": 256,
        "gen_ai.request.temperature": 0.2,
        "orchid.llm.purpose": "unspecified",
        "gen_ai.response.model": "gpt-4o-2024-08-06",
        "gen_ai.usage.input_tokens": 120,
        "gen_ai.usage.output_tokens": 30,
    }
    assert span.instrumentation_scope.schema_url == gt.SEMCONV_SCHEMA_URL


def test_anthropic_span_omits_temperature_because_it_is_never_sent(otel) -> None:  # type: ignore[no-untyped-def]
    client, fake = _anthropic()
    asyncio.run(
        client.acomplete(MESSAGES, model="claude-sonnet-4-6", max_tokens=64, temperature=0.9)
    )
    assert "temperature" not in fake.kwargs
    (span,) = otel.spans.get_finished_spans()
    assert span.attributes["gen_ai.provider.name"] == "anthropic"
    assert "gen_ai.request.temperature" not in span.attributes


def test_failure_marks_the_span_and_reraises(otel) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(TimeoutError):
        asyncio.run(_openai(TimeoutError(SECRET)).acomplete(MESSAGES, model="gpt-4o"))
    (span,) = otel.spans.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert span.attributes["error.type"] == "TimeoutError"
    assert span.events == ()  # no exception event: its message could echo the request
    duration = _metric_points(otel.reader)["gen_ai.client.operation.duration"]
    assert duration[0].attributes["error.type"] == "TimeoutError"


def test_no_content_or_session_data_reaches_telemetry(otel) -> None:  # type: ignore[no-untyped-def]
    for fail in (None, RuntimeError(SECRET)):
        try:
            asyncio.run(_openai(fail).acomplete(MESSAGES, model="gpt-4o"))
        except RuntimeError:
            pass
    dumped = [
        str(dict(s.attributes)) + str(s.events) + s.name for s in otel.spans.get_finished_spans()
    ]
    dumped += [str(p.attributes) for pts in _metric_points(otel.reader).values() for p in pts]
    assert dumped
    for text in dumped:
        assert "hunter2" not in text and "persona" not in text and "session" not in text


# --- metrics -------------------------------------------------------------------------


def test_duration_and_token_usage_metrics(otel) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_openai().acomplete(MESSAGES, model="gpt-4o"))
    points = _metric_points(otel.reader)
    (dur,) = points["gen_ai.client.operation.duration"]
    assert dur.count == 1 and dur.attributes["gen_ai.provider.name"] == "openai"
    by_type = {
        p.attributes["gen_ai.token.type"]: p.sum for p in points["gen_ai.client.token.usage"]
    }
    assert by_type == {"input": 120, "output": 30}


# --- purposes and agent spans ----------------------------------------------------------


def test_purpose_labels_calls_and_inner_override_false_keeps_outer(otel) -> None:  # type: ignore[no-untyped-def]
    async def run() -> None:
        with gt.llm_purpose("judge_audit"):
            with gt.llm_purpose("shadow_judge", override=False):
                await _openai().acomplete(MESSAGES, model="m1")
        with gt.llm_purpose("shadow_judge", override=False):
            await _openai().acomplete(MESSAGES, model="m2")
        with gt.llm_purpose("report"):
            with gt.llm_purpose("report_review"):
                await _openai().acomplete(MESSAGES, model="m3")
        await _openai().acomplete(MESSAGES, model="m4")

    asyncio.run(run())
    got = {s.name: s.attributes["orchid.llm.purpose"] for s in otel.spans.get_finished_spans()}
    assert got == {
        "chat m1": "judge_audit",
        "chat m2": "shadow_judge",
        "chat m3": "report_review",
        "chat m4": "unspecified",
    }


def test_purpose_reaches_tasks_created_by_gather(otel) -> None:  # type: ignore[no-untyped-def]
    async def run() -> None:
        with gt.llm_purpose("shadow_judge"):
            await asyncio.gather(*(_openai().acomplete(MESSAGES, model="m") for _ in range(3)))

    asyncio.run(run())
    spans = otel.spans.get_finished_spans()
    assert len(spans) == 3
    assert {s.attributes["orchid.llm.purpose"] for s in spans} == {"shadow_judge"}


def test_sub_agent_turn_is_an_invoke_agent_span_parenting_the_chat_span(otel) -> None:  # type: ignore[no-untyped-def]
    agent = SubAgent(AgentName.DELTA, _openai())
    asyncio.run(agent.respond("sess-1", SECRET))
    spans = {s.name: s for s in otel.spans.get_finished_spans()}
    outer, inner = spans["invoke_agent DELTA"], spans["chat gpt-4o"]
    assert outer.kind is SpanKind.INTERNAL
    assert dict(outer.attributes) == {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": "DELTA",
        "gen_ai.agent.version": "v1",
        "orchid.llm.purpose": "sub_agent",
    }
    assert inner.parent is not None and inner.parent.span_id == outer.context.span_id
    assert inner.attributes["orchid.llm.purpose"] == "sub_agent"


def test_agent_span_records_failures(otel) -> None:  # type: ignore[no-untyped-def]
    agent = SubAgent(AgentName.NOVA, _openai(ConnectionError("x")))
    with pytest.raises(ConnectionError):
        asyncio.run(agent.respond("s", "hi"))
    spans = {s.name: s for s in otel.spans.get_finished_spans()}
    assert spans["invoke_agent NOVA"].attributes["error.type"] == "ConnectionError"
    assert spans["invoke_agent NOVA"].status.status_code is StatusCode.ERROR


# --- names pinned to the semantic conventions ----------------------------------------


def test_attribute_and_metric_names_match_the_installed_semconv() -> None:
    from opentelemetry.semconv._incubating.attributes import gen_ai_attributes as g
    from opentelemetry.semconv._incubating.metrics import gen_ai_metrics as m
    from opentelemetry.semconv.attributes import error_attributes as e

    assert (
        gt.OPERATION_NAME,
        gt.PROVIDER_NAME,
        gt.REQUEST_MODEL,
        gt.REQUEST_MAX_TOKENS,
        gt.REQUEST_TEMPERATURE,
        gt.RESPONSE_MODEL,
        gt.USAGE_INPUT_TOKENS,
        gt.USAGE_OUTPUT_TOKENS,
        gt.AGENT_NAME,
        gt.AGENT_VERSION,
        gt.TOKEN_TYPE,
    ) == (
        g.GEN_AI_OPERATION_NAME,
        g.GEN_AI_PROVIDER_NAME,
        g.GEN_AI_REQUEST_MODEL,
        g.GEN_AI_REQUEST_MAX_TOKENS,
        g.GEN_AI_REQUEST_TEMPERATURE,
        g.GEN_AI_RESPONSE_MODEL,
        g.GEN_AI_USAGE_INPUT_TOKENS,
        g.GEN_AI_USAGE_OUTPUT_TOKENS,
        g.GEN_AI_AGENT_NAME,
        g.GEN_AI_AGENT_VERSION,
        g.GEN_AI_TOKEN_TYPE,
    )
    assert gt.ERROR_TYPE == e.ERROR_TYPE
    assert (gt.METRIC_DURATION, gt.METRIC_TOKEN_USAGE) == (
        m.GEN_AI_CLIENT_OPERATION_DURATION,
        m.GEN_AI_CLIENT_TOKEN_USAGE,
    )
    assert g.GenAiProviderNameValues.OPENAI.value == "openai"
    assert g.GenAiProviderNameValues.ANTHROPIC.value == "anthropic"
    assert g.GenAiOperationNameValues.INVOKE_AGENT.value == "invoke_agent"
    assert not gt.PURPOSE.startswith("gen_ai.")  # custom attributes stay out of gen_ai.*


# --- export configuration -------------------------------------------------------------


def test_configure_is_a_no_op_without_an_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert gt.configure_from_env("orchid-test") is False


def test_configure_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.setenv("ORCHID_OTEL", "0")
    assert gt.configure_from_env("orchid-test") is False


# --- embeddings ---------------------------------------------------------------------


def test_embedding_batch_emits_an_embeddings_span_without_text(
    otel,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    import openai

    from services.evaluator.embeddings import OpenAIEmbeddingClient

    class _Emb:
        async def create(self, **kw: Any) -> Any:
            return SimpleNamespace(
                data=[SimpleNamespace(embedding=[0.1, 0.2])] * 2,
                usage=SimpleNamespace(total_tokens=17),
            )

    monkeypatch.setattr(
        openai, "AsyncOpenAI", lambda api_key=None: SimpleNamespace(embeddings=_Emb())
    )
    batch = asyncio.run(OpenAIEmbeddingClient("k").embed_batch([SECRET, "b"]))
    assert batch.token_count == 17
    (span,) = otel.spans.get_finished_spans()
    assert span.name == "embeddings text-embedding-3-large"
    assert span.attributes["gen_ai.operation.name"] == "embeddings"
    assert span.attributes["gen_ai.usage.input_tokens"] == 17
    assert span.attributes["orchid.embeddings.batch_size"] == 2
    assert "hunter2" not in str(dict(span.attributes))
    (tok,) = _metric_points(otel.reader)["gen_ai.client.token.usage"]
    assert tok.sum == 17 and tok.attributes["gen_ai.token.type"] == "input"
