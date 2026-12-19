"""Which stored fingerprints can be analysed together (review fix).

Cohort analyses — the fairness monitor (ADR-010), the MFRM scale and latent profiles
(ADR-012) and the validity study (ADR-013) — pool scores across candidates. Scores from
different *major* scoring versions use different formulas (2.0.0 replaced the 0.5
fallbacks with ``insufficient_evidence``; 3.0.0 added outcome-conditioned efficiency and
verification), so pooling them would report formula changes as group or person
differences. Minor and patch versions keep the formulas comparable, and the MFRM rater
facet absorbs their severity shifts.

A fingerprint without provenance predates Sprint 11 and is never comparable.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from services.evaluator.scoring import SCORING_VERSION


def scoring_major(version: str | None) -> int | None:
    if not version:
        return None
    head = version.split(".", 1)[0]
    return int(head) if head.isdigit() else None


CURRENT_SCORING_MAJOR = scoring_major(SCORING_VERSION)


def is_comparable(fingerprint: Mapping[str, Any]) -> bool:
    """True when the fingerprint was scored under the current major scoring version."""
    provenance = fingerprint.get("provenance") or {}
    return scoring_major(provenance.get("scoring_version")) == CURRENT_SCORING_MAJOR
