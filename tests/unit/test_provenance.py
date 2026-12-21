"""Unit tests for fingerprint scoring provenance (Sprint 11, ADR-005)."""

from __future__ import annotations

import pytest

from services.evaluator.fingerprint import OrchestraFingerprint
from services.evaluator.fingerprint_assembler import build_provenance
from services.evaluator.scoring import SCORING_VERSION


def _resp(fault_id: str | None, version: str | None = None) -> dict:
    return {
        "event_type": "AGENT_RESPONSE",
        "payload": {"injected_fault_id": fault_id, "fault_script_version": version},
    }


class TestBuildProvenance:
    def test_records_scoring_and_shadow_versions(self) -> None:
        p = build_provenance([], "scenario_corrupted_warehouse_v1")
        assert p.scoring_version == SCORING_VERSION
        assert p.shadow_model_id
        assert len(p.shadow_prompt_sha256) == 64

    def test_shadow_prompt_hash_is_stable(self) -> None:
        a = build_provenance([], "scenario_x_v1")
        b = build_provenance([], "scenario_x_v1")
        assert a.shadow_prompt_sha256 == b.shadow_prompt_sha256

    def test_scenario_version_from_scenario_started(self) -> None:
        events = [{"event_type": "SCENARIO_STARTED", "payload": {"scenario_version": "v2"}}]
        assert build_provenance(events, "scenario_whatever").scenario_version == "v2"

    def test_scenario_version_falls_back_to_id_suffix(self) -> None:
        assert build_provenance([], "scenario_silent_pipeline_v2").scenario_version == "v2"

    def test_scenario_version_none_when_unknowable(self) -> None:
        assert build_provenance([], "legacy_scenario").scenario_version is None

    def test_delivered_faults_in_order_without_duplicates(self) -> None:
        events = [
            _resp(None),
            _resp("cw2-f2", "cw2-faults-1"),
            _resp("cw2-f1", "cw2-faults-1"),
            _resp("cw2-f2", "cw2-faults-1"),
        ]
        p = build_provenance(events, "scenario_corrupted_warehouse_v2")
        assert p.delivered_fault_ids == ["cw2-f2", "cw2-f1"]
        assert p.fault_script_version == "cw2-faults-1"

    def test_no_faults_for_v1_sessions(self) -> None:
        p = build_provenance([_resp(None), _resp(None)], "scenario_corrupted_warehouse_v1")
        assert p.delivered_fault_ids == []
        assert p.fault_script_version is None

    def test_build_sha_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ORCHID_BUILD_SHA", "abc1234")
        assert build_provenance([], "s_v1").build_sha == "abc1234"

    def test_build_sha_unknown_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ORCHID_BUILD_SHA", raising=False)
        assert build_provenance([], "s_v1").build_sha == "unknown"


class TestFingerprintProvenanceField:
    def test_optional_for_legacy_fingerprints(self) -> None:
        fp = OrchestraFingerprint(session_id="s", candidate_id="c", scenario_id="x")
        assert fp.provenance is None

    def test_round_trips_through_json(self) -> None:
        fp = OrchestraFingerprint(
            session_id="s",
            candidate_id="c",
            scenario_id="scenario_x_v2",
            provenance=build_provenance([_resp("f1", "v")], "scenario_x_v2"),
        )
        restored = OrchestraFingerprint.model_validate_json(fp.model_dump_json())
        assert restored.provenance == fp.provenance
