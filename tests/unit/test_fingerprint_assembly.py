"""End-to-end assemble_fingerprint with in-memory fakes (no LLM, Qdrant or network)."""

from __future__ import annotations

import asyncio
import json

from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.evaluator.fingerprint import OrchestraFingerprint
from services.evaluator.fingerprint_assembler import assemble_fingerprint

from ._session_builder import SessionBuilder

_SHADOW_REPLY = json.dumps(
    {
        "prompt_scores": [
            {"event_id": "p1", "clarity": 8, "specificity": 6, "context_richness": 7},
            {"event_id": "p2", "clarity": 4, "specificity": 5, "context_richness": 3},
        ],
        "reasoning_trace": ["Audited schema first."],
        "style_cluster": "debugger",
        "style_narrative": "Methodical.",
    }
)


class _FakeLLM(LLMClient):
    """Answers Shadow Agent samples and the report writer; captures what each was sent."""

    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []

    @property
    def shadow_calls(self) -> list[list[dict[str, str]]]:
        return [c for c in self.calls if "Shadow Agent" in c[0]["content"]]

    @property
    def report_call(self) -> list[dict[str, str]]:
        (only,) = [c for c in self.calls if "Shadow Agent" not in c[0]["content"]]
        return only

    async def acomplete(
        self,
        messages: list[dict[str, str]],
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> LLMResponse:
        self.calls.append(messages)
        is_shadow = "Shadow Agent" in messages[0]["content"]
        content = _SHADOW_REPLY if is_shadow else "## Report"
        return LLMResponse(
            content=content, model=model, latency_ms=1, prompt_tokens=1, completion_tokens=1
        )


class _NoVectorsQdrant:
    async def get_session_vectors(self, session_id: str) -> list[list[float]]:
        return []


def _v2_session() -> dict:
    b = SessionBuilder()
    b.events.append(
        {
            "event_id": "p1",
            "event_type": "PROMPT_SENT",
            "timestamp": "2026-01-01T00:00:05+00:00",
            "payload": {"agent": "DELTA", "text": "inspect customers"},
        }
    )
    b.events.append(
        {
            "event_id": "p2",
            "event_type": "PROMPT_SENT",
            "timestamp": "2026-01-01T00:00:06+00:00",
            "payload": {"agent": "DELTA", "text": "fix it"},
        }
    )
    fault = b.response(10, fault_id="cw2-f1", text="Use `signup_at`.")
    b.correct(fault, 40)
    for i in range(5):
        b.response(100 + i)
    b.end(3000)
    return {
        "session_id": "sess_v2_test",
        "candidate_id": "cand_1",
        "scenario_id": "scenario_corrupted_warehouse_v2",
        "events": b.events,
    }


def _assemble(session: dict) -> tuple[OrchestraFingerprint, _FakeLLM]:
    llm = _FakeLLM()
    fp = asyncio.run(
        assemble_fingerprint(
            session,
            llm_client=llm,
            embedding_client=None,  # type: ignore[arg-type]  # unused with skip_etl
            qdrant_store=_NoVectorsQdrant(),  # type: ignore[arg-type]
            skip_etl=True,
        )
    )
    return fp, llm


class TestAssembleV2Session:
    def test_uses_labelled_methods_from_scenario_fault_script(self) -> None:
        fp, _ = _assemble(_v2_session())
        assert fp.score_details["trust_calibration"].method == "signal_detection_auc"
        assert fp.score_details["correction_velocity"].method == (
            "km_restricted_mean_detection_time"
        )

    def test_scoreset_mirrors_details(self) -> None:
        fp, _ = _assemble(_v2_session())
        for name, result in fp.score_details.items():
            assert getattr(fp.scores, name) == result.value

    def test_missing_v2_baseline_is_insufficient_not_neutral(self) -> None:
        fp, _ = _assemble(_v2_session())
        assert fp.scores.efficiency_ratio is None
        assert fp.score_details["efficiency_ratio"].status == "insufficient_evidence"
        assert not fp.is_complete

    def test_no_chaos_is_insufficient(self) -> None:
        fp, _ = _assemble(_v2_session())
        assert fp.score_details["chaos_resilience"].status == "insufficient_evidence"

    def test_report_writer_sees_status_and_intervals(self) -> None:
        _, llm = _assemble(_v2_session())
        report_call = llm.report_call
        assert "insufficient_evidence" in report_call[0]["content"]  # instruction
        summary = json.loads(report_call[1]["content"].split("\n\n", 1)[1])
        assert summary["scores"]["efficiency_ratio"]["value"] is None
        assert summary["scores"]["efficiency_ratio"]["status"] == "insufficient_evidence"
        assert "trust_profile" in summary["scores"]["trust_calibration"]
        assert summary["scores"]["decomposition_score"]["interval_90"] is not None

    def test_report_writer_never_sees_fault_ids(self) -> None:
        _, llm = _assemble(_v2_session())
        assert "cw2-f1" not in json.dumps(llm.report_call)

    def test_provenance_records_scoring_v3_and_delivered_fault(self) -> None:
        fp, _ = _assemble(_v2_session())
        assert fp.provenance is not None
        assert fp.provenance.scoring_version.startswith("3.")
        assert fp.provenance.delivered_fault_ids == ["cw2-f1"]

    def test_shadow_agent_sampled_k_times_and_reliability_recorded(self, monkeypatch) -> None:
        monkeypatch.setenv("ORCHID_SHADOW_SAMPLES", "3")
        fp, llm = _assemble(_v2_session())
        assert len(llm.shadow_calls) == 3
        judge = fp.judge_reliability
        assert judge is not None
        assert judge.samples_requested == judge.samples_used == 3
        # Identical replies with variation between prompts: perfect self-agreement.
        assert judge.alpha_ordinal == 1.0
        assert judge.band == "high"
        assert fp.provenance is not None
        assert fp.provenance.shadow_samples == 3
        assert fp.provenance.shadow_rubric_version == "bars-v1"

    def test_decomposition_details_carry_judge_reliability(self) -> None:
        fp, llm = _assemble(_v2_session())
        details = fp.score_details["decomposition_score"].details
        assert details["judge_reliability"] == "high"
        summary = json.loads(llm.report_call[1]["content"].split("\n\n", 1)[1])
        assert summary["scores"]["decomposition_score"]["judge_reliability"] == "high"

    def test_round_trips_through_json(self) -> None:
        fp, _ = _assemble(_v2_session())
        restored = OrchestraFingerprint.model_validate_json(fp.model_dump_json())
        assert restored.score_details == fp.score_details
        assert restored.judge_reliability == fp.judge_reliability

    def test_reassembly_is_reproducible(self) -> None:
        a, _ = _assemble(_v2_session())
        b, _ = _assemble(_v2_session())
        assert a.score_details == b.score_details


class TestAssembleV1Session:
    def test_v1_fixture_uses_legacy_methods(self) -> None:
        from pathlib import Path

        session = json.loads(
            (Path(__file__).parents[2] / "data" / "synthetic" / "session_001.json").read_text(
                encoding="utf-8"
            )
        )
        fp, _ = _assemble(session)
        assert fp.score_details["trust_calibration"].method.startswith("legacy_")
        assert fp.scores.efficiency_ratio is not None  # v1 has its baseline

    def test_scoring_v3_adds_verification_and_strategy_map(self) -> None:
        from pathlib import Path

        session = json.loads(
            (Path(__file__).parents[2] / "data" / "synthetic" / "session_001.json").read_text(
                encoding="utf-8"
            )
        )
        fp, llm = _assemble(session)
        assert fp.score_details["efficiency_ratio"].method == "legacy_ai_solo_duration_ratio"
        assert fp.score_details["chaos_resilience"].method == "hmm_incident_conformance"
        verif = fp.score_details["verification"]
        assert verif.method == "checked_before_moving_on"
        assert fp.scores.verification == verif.value
        sm = fp.strategy_map
        assert sm is not None and sm.model_version == "incident-hmm-1"
        assert sm.chaos_at_sec == 1800.0
        summary = json.loads(llm.report_call[1]["content"].split("\n\n", 1)[1])
        assert summary["strategy"]["phase_share"] == sm.phase_share
        assert "verification" in summary["scores"]
        restored = OrchestraFingerprint.model_validate_json(fp.model_dump_json())
        assert restored.strategy_map == sm


# --- Sprint 19: grounded report (ADR-015) ------------------------------------------------


class _CitingLLM(_FakeLLM):
    """A report writer that cites the evidence it is given, plus one unsupported line."""

    async def acomplete(self, messages, model, max_tokens=1024, temperature=0.7):  # type: ignore[no-untyped-def]
        if "Shadow Agent" in messages[0]["content"]:
            return await super().acomplete(messages, model, max_tokens, temperature)
        self.calls.append(messages)
        summary = json.loads(messages[1]["content"].split("\n\n", 1)[1])
        lines = ["## Summary", ""]
        for item in summary["evidence"][:4]:
            lines.append(f"{item['text']} [{item['id']}].")
        lines.append("They would be a strong hire [E1].")
        return LLMResponse(
            content="\n".join(lines),
            model=model,
            latency_ms=1,
            prompt_tokens=1,
            completion_tokens=1,
        )


class TestGroundedReport:
    def test_writer_receives_the_evidence_catalogue(self) -> None:
        _, llm = _assemble(_v2_session())
        summary = json.loads(llm.report_call[1]["content"].split("\n\n", 1)[1])
        assert summary["evidence"][0]["id"] == "E1"
        assert {"id", "kind", "text"} == set(summary["evidence"][0])
        assert "reasoning_trace" not in summary  # reaches the writer only as evidence

    def test_uncited_placeholder_report_falls_back(self) -> None:
        fp, _ = _assemble(_v2_session())
        assert fp.report_grounding is not None
        assert fp.report_grounding.status == "fallback"
        assert fp.report_markdown.startswith("## Session summary")

    def test_cited_report_is_kept_minus_the_hiring_line(self) -> None:
        llm = _CitingLLM()
        fp = asyncio.run(
            assemble_fingerprint(
                _v2_session(),
                llm_client=llm,
                embedding_client=None,  # type: ignore[arg-type]
                qdrant_store=_NoVectorsQdrant(),
                skip_etl=True,
            )
        )  # type: ignore[arg-type]
        g = fp.report_grounding
        assert g is not None and g.status == "grounded"
        assert [r.rule for r in g.removed] == ["hiring_recommendation"]
        assert "strong hire" not in (fp.report_markdown or "")
        assert "### Evidence" in (fp.report_markdown or "")
