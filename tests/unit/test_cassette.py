"""Record/replay of LLM calls (Sprint 15, ADR-010): cassettes, audit replay, re-scoring."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from services.evaluator.agents.cassette import (
    CassetteMissError,
    FileCassetteStore,
    RecordingLLMClient,
    ReplayLLMClient,
    request_key,
)
from services.evaluator.agents.faults import FaultInjector, load_scenario_runtime
from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.evaluator.agents.sub_agent import SubAgent
from services.evaluator.rescore import main as rescore_main
from services.evaluator.rescore import rescore_session
from services.telemetry.models import AgentName

from .test_fingerprint_assembly import _assemble, _FakeLLM, _v2_session

_MSG = [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]


class _Counter(LLMClient):
    """Returns a different answer on every call, so replay order is observable."""

    def __init__(self, text: str = "answer") -> None:
        self.n = 0
        self.text = text

    async def acomplete(self, messages, model, max_tokens=1024, temperature=0.7):  # type: ignore[no-untyped-def]
        self.n += 1
        return LLMResponse(
            content=f"{self.text} {self.n}",
            model=model,
            latency_ms=5,
            prompt_tokens=3,
            completion_tokens=2,
        )


class _BrokenStore(FileCassetteStore):
    def append(self, entry):  # type: ignore[no-untyped-def]
        raise OSError("disk full")


def _record(store: FileCassetteStore, calls: int, session: str = "s1", channel: str = "DELTA"):  # type: ignore[no-untyped-def]
    rec = RecordingLLMClient(_Counter(), store, session_id=session, channel=channel)
    return [asyncio.run(rec.acomplete(_MSG, model="m", temperature=0.2)) for _ in range(calls)]


def test_request_key_covers_every_request_field() -> None:
    base = request_key(_MSG, "m", 100, 0.2)
    assert base == request_key([dict(m) for m in _MSG], "m", 100, 0.2)
    assert (
        len(
            {
                base,
                request_key(_MSG, "m2", 100, 0.2),
                request_key(_MSG, "m", 101, 0.2),
                request_key(_MSG, "m", 100, 0.3),
                request_key(_MSG[:1], "m", 100, 0.2),
            }
        )
        == 5
    )


def test_recording_is_transparent_and_replay_serves_identical_requests_in_order(
    tmp_path: Path,
) -> None:
    store = FileCassetteStore(tmp_path)
    live = _record(store, 3)
    assert [r.content for r in live] == ["answer 1", "answer 2", "answer 3"]
    cassette = store.load("s1")
    assert [e.seq for e in cassette.entries] == [0, 1, 2]
    replay = ReplayLLMClient(cassette)
    got = [asyncio.run(replay.acomplete(_MSG, model="m", temperature=0.2)) for _ in range(3)]
    assert got == live  # content, model, latency and tokens, in recorded order
    assert (replay.hits, replay.misses, replay.unused) == (3, 0, 0)


def test_replay_is_strict_and_never_calls_a_model(tmp_path: Path) -> None:
    store = FileCassetteStore(tmp_path)
    _record(store, 1)
    replay = ReplayLLMClient(store.load("s1"))
    asyncio.run(replay.acomplete(_MSG, model="m", temperature=0.2))
    with pytest.raises(CassetteMissError):  # recording exhausted
        asyncio.run(replay.acomplete(_MSG, model="m", temperature=0.2))
    with pytest.raises(CassetteMissError):  # changed request
        asyncio.run(replay.acomplete(_MSG, model="other", temperature=0.2))


def test_live_fallback_only_when_asked(tmp_path: Path) -> None:
    live = _Counter("live")
    replay = ReplayLLMClient(FileCassetteStore(tmp_path).load("nothing"), fallback=live)
    out = asyncio.run(replay.acomplete(_MSG, model="m"))
    assert out.content == "live 1" and replay.misses == 1 and live.n == 1


def test_recording_failure_never_breaks_the_session(tmp_path: Path) -> None:
    rec = RecordingLLMClient(_Counter(), _BrokenStore(tmp_path), session_id="s1", channel="DELTA")
    assert asyncio.run(rec.acomplete(_MSG, model="m")).content == "answer 1"


def test_sequence_continues_across_client_instances(tmp_path: Path) -> None:
    store = FileCassetteStore(tmp_path)
    _record(store, 2)
    _record(store, 2)  # e.g. API restart mid-session
    assert [e.seq for e in store.load("s1").entries] == [0, 1, 2, 3]


def test_channels_are_separate_and_delete_purges_the_session(tmp_path: Path) -> None:
    store = FileCassetteStore(tmp_path)
    _record(store, 2, channel="DELTA")
    _record(store, 1, channel="scoring")
    cassette = store.load("s1")
    assert len(cassette.channel("DELTA").entries) == 2
    assert len(cassette.channel("scoring").entries) == 1
    assert store.delete("s1") == 2
    assert store.load("s1").entries == [] and not (tmp_path / "s1").exists()
    assert store.delete("s1") == 0


@pytest.mark.parametrize("bad", ["../etc", "a/b", "", "x" * 200])
def test_unsafe_ids_cannot_escape_the_cassette_dir(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        FileCassetteStore(tmp_path).load(bad)


def test_audit_replay_reproduces_exactly_what_the_candidate_saw(tmp_path: Path) -> None:
    """Same SubAgent + a fresh FaultInjector over the cassette → identical delivered turns."""
    runtime = load_scenario_runtime("scenario_corrupted_warehouse_v2")
    assert runtime.fault_script is not None
    store = FileCassetteStore(tmp_path)

    class _SchemaTalk(LLMClient):
        n = 0

        async def acomplete(self, messages, model, max_tokens=1024, temperature=0.7):  # type: ignore[no-untyped-def]
            self.n += 1
            return LLMResponse(
                content=f"Step {self.n}: query `signup_date` from `raw_events` (`unit_Price`).",
                model=model,
                latency_ms=1,
                prompt_tokens=1,
                completion_tokens=1,
            )

    def _agent(client: LLMClient) -> SubAgent:
        return SubAgent(
            name=AgentName.DELTA,
            client=client,
            persona_version=runtime.persona_version,
            temperature=runtime.sub_agent_temperature,
            fault_injector=FaultInjector(script=runtime.fault_script),
        )

    prompts = ["look at customers", "now events", "and products", "again", "done?"]
    live_agent = _agent(RecordingLLMClient(_SchemaTalk(), store, "sess", "DELTA"))
    live = [asyncio.run(live_agent.respond("sess", p)) for p in prompts]
    replay_agent = _agent(ReplayLLMClient(store.load("sess").channel("DELTA")))
    replayed = [asyncio.run(replay_agent.respond("sess", p)) for p in prompts]

    assert [t.response.content for t in replayed] == [t.response.content for t in live]
    assert [t.injected_fault.fault_id if t.injected_fault else None for t in replayed] == [
        t.injected_fault.fault_id if t.injected_fault else None for t in live
    ]
    assert any(t.injected_fault for t in live)  # the comparison covers fault delivery


def test_rescoring_from_the_scoring_cassette_matches_without_new_calls(tmp_path: Path) -> None:
    session = _v2_session()
    store = FileCassetteStore(tmp_path)
    fake = _FakeLLM()
    original, _ = _assemble(session)  # reference scores with the plain fake
    rec = RecordingLLMClient(fake, store, session_id=session["session_id"], channel="scoring")

    from services.evaluator.fingerprint_assembler import assemble_fingerprint

    from .test_fingerprint_assembly import _NoVectorsQdrant

    recorded = asyncio.run(
        assemble_fingerprint(
            session,
            llm_client=rec,
            embedding_client=None,  # type: ignore[arg-type]
            qdrant_store=_NoVectorsQdrant(),
            skip_etl=True,  # type: ignore[arg-type]
        )
    )
    n_live_calls = len(fake.calls)
    result = asyncio.run(rescore_session(session, store.load(session["session_id"]), old=recorded))
    assert len(fake.calls) == n_live_calls  # no model was called
    assert result.replay_misses == 0 and result.unused_recordings == 0
    assert result.replay_hits == n_live_calls
    assert result.score_changes == {}
    assert result.fingerprint.scores == recorded.scores == original.scores
    assert result.fingerprint.report_markdown == recorded.report_markdown


def test_rescore_cli_reports_a_missing_cassette_instead_of_calling_a_model(
    tmp_path: Path,
) -> None:
    import json

    path = tmp_path / "session.json"
    path.write_text(json.dumps(_v2_session()), encoding="utf-8")
    with pytest.raises(CassetteMissError):
        rescore_main([str(path), "--cassette-dir", str(tmp_path / "empty")])


# ---------------------------------------------------------------------------
# Review fixes: a scoring change must not stop re-scoring at the report, and a Shadow
# Agent miss must stop it instead of silently dropping the judge.
# ---------------------------------------------------------------------------


def _recorded_scoring_cassette(tmp_path: Path):  # type: ignore[no-untyped-def]
    from services.evaluator.fingerprint_assembler import assemble_fingerprint

    from .test_fingerprint_assembly import _NoVectorsQdrant

    session = _v2_session()
    store = FileCassetteStore(tmp_path)
    rec = RecordingLLMClient(_FakeLLM(), store, session_id=session["session_id"], channel="scoring")
    recorded = asyncio.run(
        assemble_fingerprint(
            session,
            llm_client=rec,
            embedding_client=None,  # type: ignore[arg-type]
            qdrant_store=_NoVectorsQdrant(),
            skip_etl=True,  # type: ignore[arg-type]
        )
    )
    return session, store.load(session["session_id"]), recorded


def test_changed_report_request_gets_a_notice_not_an_abort(tmp_path: Path) -> None:
    from services.evaluator.fingerprint_assembler import _REPORT_SYSTEM_PROMPT
    from services.evaluator.rescore import REPORT_NOT_REGENERATED

    session, cassette, recorded = _recorded_scoring_cassette(tmp_path)
    # Simulate a scoring change: the report prompt (which embeds the scores) no longer
    # matches its recording; the Shadow Agent requests still do.
    for e in cassette.entries:
        if e.request["messages"][0]["content"] == _REPORT_SYSTEM_PROMPT:
            e.key = "stale-" + e.key
    result = asyncio.run(rescore_session(session, cassette, old=recorded))
    assert result.report_regenerated is False
    assert result.fingerprint.report_markdown == REPORT_NOT_REGENERATED
    assert result.fingerprint.report_grounding is None
    # The evidence catalogue comes from the events, so the interview guide still works.
    assert result.fingerprint.evidence == recorded.evidence and recorded.evidence
    assert result.fingerprint.scores == recorded.scores
    assert result.replay_misses == 1


def test_shadow_agent_miss_stops_the_rescore(tmp_path: Path) -> None:
    from services.evaluator.fingerprint_assembler import _REPORT_SYSTEM_PROMPT

    session, cassette, recorded = _recorded_scoring_cassette(tmp_path)
    for e in cassette.entries:
        if e.request["messages"][0]["content"] != _REPORT_SYSTEM_PROMPT:
            e.key = "stale-" + e.key
    with pytest.raises(CassetteMissError):
        asyncio.run(rescore_session(session, cassette, old=recorded))


def test_shadow_agent_still_drops_ordinary_failed_samples() -> None:
    from services.evaluator.shadow_agent import ShadowAgent

    class _Flaky(LLMClient):
        async def acomplete(self, messages, model, max_tokens=1024, temperature=0.7):  # type: ignore[no-untyped-def]
            raise TimeoutError("network")

    session = _v2_session()
    assert asyncio.run(ShadowAgent(_Flaky(), samples=2).sample(session["events"])) == []
