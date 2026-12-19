"""Demo tenant fixture (data/synthetic/demo): current, synthetic and complete."""

from __future__ import annotations

import json

from services.api.demo import _CURRENT_MARKER, _demo_rows
from services.evaluator.fingerprint import OrchestraFingerprint
from services.evaluator.scoring import SCORING_VERSION


def test_fixture_fingerprints_validate_and_are_current() -> None:
    rows = _demo_rows()
    assert len(rows) == 4
    marker = _CURRENT_MARKER.strip("%")
    for row in rows:
        fp = OrchestraFingerprint.model_validate(row["fingerprint"])
        assert fp.provenance is not None
        # Regenerate with `python -m data.synthetic.demo.build_demo_fingerprints` after a
        # scoring change, so the demo shows what the current version produces.
        assert fp.provenance.scoring_version == SCORING_VERSION
        assert fp.evidence and fp.report_grounding is not None
        assert fp.report_grounding.status == "grounded"
        assert fp.strategy_map is not None and fp.score_details
        assert marker in json.dumps(row["fingerprint"])


def test_fixture_is_synthetic() -> None:
    for row in _demo_rows():
        fp = row["fingerprint"]
        assert row["name"] in {"Alex Rivera", "Jordan Kim", "Sam Okafor", "Morgan Ellis"}
        assert fp["scenario_id"].endswith("_v2")
