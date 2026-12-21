"""Assignment of scenario forms to candidates (Sprint 26, ADR-022, ``assign-1``).

A client may ask for a *template* (a scenario family: the parent scenario plus its published
AIG variants, ADR-014/019) instead of a fixed scenario id. This module decides which form the
candidate takes. It is pure: the caller supplies the family, the candidate's history, the
tenant's latest form calibration and the exposure counts, and gets back an auditable record.

Eligibility (every reason is recorded, nothing is silently dropped):

* **Published and QA-passed.** The parent is hand-authored; a variant needs a passing QA report.
* **Scoreable (rule 4).** At least ``MIN_BASELINE_RUNS`` AI-solo runs of that exact form, so
  ``efficiency_ratio`` is never ``null`` because of the assignment.
* **Retakes.** A candidate never takes the same form twice and, by default, never sees a
  domain pack again (same pack = same names, the exposure the variants exist to remove).
* **Difficulty.** Operational forms are the parent and the variants calibrated as
  ``parallel`` to it (TOST, ±0.3 logits). A form calibrated as ``different`` is never
  assigned. Uncalibrated or ``undetermined`` forms are only used in field-test mode, which
  the client opts into, and then for a bounded share of assignments.

Selection is randomized *and* exposure-balanced: among the eligible forms of the drawn pool,
the band of least-used forms (``min + balance_slack``) is kept, and one is drawn uniformly
with a seed derived from (policy, tenant, candidate, template, attempt). Random assignment is
what makes the MFRM ``equivalent_groups`` linking assumption (ADR-012) hold by design rather
than by hope. Given the band and the seed, anyone can recompute the choice.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from services.evaluator.baseline import BASELINES_DIR, MIN_BASELINE_RUNS, load_distribution
from services.evaluator.difficulty import FormsReport
from services.orchestrator.aig import (
    REPO_ROOT,
    TEMPLATES_DIR,
    VARIANT_QA_DIR,
    VariantSpec,
    load_parent_config,
    load_template,
    parent_spec,
)

ASSIGNMENT_VERSION = "assign-1"

FormCalibration = Literal["parent", "parallel", "undetermined", "not_calibrated", "different"]
Pool = Literal["operational", "field_test"]
ExclusionReason = Literal[
    "qa_not_passed",
    "no_ai_solo_baseline",
    "already_taken",
    "seen_domain_pack",
    "different_difficulty",
    "not_yet_parallel",
]


class AssignmentPolicy(BaseModel):
    version: str = ASSIGNMENT_VERSION
    # Share of assignments that go to field-test forms when the client opts in and both
    # pools are non-empty. Bounded so most candidates still take a calibrated form.
    field_test_share: float = Field(default=0.2, ge=0.0, le=0.5)
    # A form is in the draw band when its exposure is ≤ the pool minimum + this slack.
    balance_slack: int = Field(default=1, ge=0)
    min_baseline_runs: int = Field(default=MIN_BASELINE_RUNS, ge=1)
    avoid_seen_packs: bool = True


DEFAULT_POLICY = AssignmentPolicy()


class FormInfo(BaseModel):
    """Static facts about one form of a family."""

    scenario_id: str
    domain_pack: str
    is_parent: bool = False
    qa_passed: bool
    baseline_runs: int = Field(ge=0)


class TemplateFamily(BaseModel):
    template_id: str
    parent_scenario_id: str
    forms: list[FormInfo]

    def form(self, scenario_id: str) -> FormInfo | None:
        return next((f for f in self.forms if f.scenario_id == scenario_id), None)


class FormEligibility(BaseModel):
    scenario_id: str
    domain_pack: str
    calibration: FormCalibration
    pool: Pool | None = None
    reason: ExclusionReason | None = None


class AssignmentRecord(BaseModel):
    version: str = ASSIGNMENT_VERSION
    template_id: str
    tenant_id: str
    candidate_id: str
    attempt: int = Field(ge=0)  # forms of this family the candidate had already taken
    field_test: bool
    policy: AssignmentPolicy
    seed: str
    pool: Pool
    eligibility: list[FormEligibility]
    band: list[str]
    scenario_id: str
    calibration: FormCalibration
    # Global exposure counts at assignment time. Internal: they reveal other tenants'
    # volume, so ``public()`` leaves them out. The band and the seed suffice to verify.
    exposure: dict[str, int] = Field(default_factory=dict)

    def public(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude={"exposure"})


class NoEligibleFormError(Exception):
    def __init__(self, template_id: str, eligibility: list[FormEligibility]) -> None:
        super().__init__(f"no eligible form of template {template_id!r} for this candidate")
        self.template_id = template_id
        self.eligibility = eligibility


# ---------------------------------------------------------------------------
# Calibration status per form
# ---------------------------------------------------------------------------


def form_calibrations(
    family: TemplateFamily, report: FormsReport | None
) -> dict[str, FormCalibration]:
    """Each form's status from the tenant's latest forms report (none → uncalibrated)."""
    by_id = {f.scenario_id: f.status for f in report.forms} if report else {}
    out: dict[str, FormCalibration] = {}
    for f in family.forms:
        out[f.scenario_id] = "parent" if f.is_parent else by_id.get(f.scenario_id, "not_calibrated")
    return out


# ---------------------------------------------------------------------------
# Eligibility and selection
# ---------------------------------------------------------------------------


def eligibility(
    family: TemplateFamily,
    calibrations: Mapping[str, FormCalibration],
    history: Sequence[str],
    *,
    field_test: bool,
    policy: AssignmentPolicy = DEFAULT_POLICY,
) -> list[FormEligibility]:
    """Every form of the family with the pool it belongs to or the reason it is excluded.

    ``history`` holds the scenario ids the candidate already took (any family)."""
    taken = set(history)
    seen_packs = {f.domain_pack for f in family.forms if f.scenario_id in taken}
    out = []
    for f in sorted(family.forms, key=lambda x: x.scenario_id):
        cal = calibrations.get(f.scenario_id, "parent" if f.is_parent else "not_calibrated")
        reason: ExclusionReason | None = None
        pool: Pool | None = None
        if not f.qa_passed:
            reason = "qa_not_passed"
        elif f.baseline_runs < policy.min_baseline_runs:
            reason = "no_ai_solo_baseline"
        elif f.scenario_id in taken:
            reason = "already_taken"
        elif policy.avoid_seen_packs and f.domain_pack in seen_packs:
            reason = "seen_domain_pack"
        elif cal == "different":
            reason = "different_difficulty"
        elif cal in ("parent", "parallel"):
            pool = "operational"
        elif field_test:
            pool = "field_test"
        else:
            reason = "not_yet_parallel"
        out.append(
            FormEligibility(
                scenario_id=f.scenario_id,
                domain_pack=f.domain_pack,
                calibration=cal,
                pool=pool,
                reason=reason,
            )
        )
    return out


def assignment_seed(
    policy: AssignmentPolicy, tenant_id: str, candidate_id: str, template_id: str, attempt: int
) -> str:
    raw = f"{policy.version}|{tenant_id}|{candidate_id}|{template_id}|{attempt}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _unit(seed: str, label: str) -> float:
    """A uniform number in [0, 1) derived from the seed (13 hex digits = 52 bits)."""
    return int(hashlib.sha256(f"{seed}|{label}".encode()).hexdigest()[:13], 16) / 16**13


def draw_band(candidates: Sequence[str], exposure: Mapping[str, int], slack: int) -> list[str]:
    """The least-exposed forms: exposure ≤ minimum + slack (sorted)."""
    if not candidates:
        return []
    low = min(exposure.get(s, 0) for s in candidates)
    return sorted(s for s in candidates if exposure.get(s, 0) <= low + slack)


def pick(band: Sequence[str], seed: str) -> str:
    return sorted(band)[int(_unit(seed, "form") * len(band))]


def assign(
    family: TemplateFamily,
    *,
    tenant_id: str,
    candidate_id: str,
    history: Sequence[str],
    calibrations: Mapping[str, FormCalibration],
    exposure: Mapping[str, int],
    field_test: bool = False,
    policy: AssignmentPolicy = DEFAULT_POLICY,
) -> AssignmentRecord:
    elig = eligibility(family, calibrations, history, field_test=field_test, policy=policy)
    family_ids = {f.scenario_id for f in family.forms}
    attempt = sum(1 for s in set(history) if s in family_ids)
    seed = assignment_seed(policy, tenant_id, candidate_id, family.template_id, attempt)
    operational = [e.scenario_id for e in elig if e.pool == "operational"]
    trial = [e.scenario_id for e in elig if e.pool == "field_test"]
    if not operational and not trial:
        raise NoEligibleFormError(family.template_id, elig)
    use_trial = bool(trial) and (not operational or _unit(seed, "pool") < policy.field_test_share)
    pool: Pool = "field_test" if use_trial else "operational"
    chosen_from = trial if use_trial else operational
    band = draw_band(chosen_from, exposure, policy.balance_slack)
    scenario_id = pick(band, seed)
    return AssignmentRecord(
        template_id=family.template_id,
        tenant_id=tenant_id,
        candidate_id=candidate_id,
        attempt=attempt,
        field_test=field_test,
        policy=policy,
        seed=seed,
        pool=pool,
        eligibility=elig,
        band=band,
        scenario_id=scenario_id,
        calibration=next(e.calibration for e in elig if e.scenario_id == scenario_id),
        exposure={s: int(exposure.get(s, 0)) for s in sorted(family_ids)},
    )


def verify(record: AssignmentRecord) -> bool:
    """Recompute the choice from the public part of a record (band + seed + pool draw)."""
    if not record.band or record.scenario_id not in record.band:
        return False
    expected_seed = assignment_seed(
        record.policy, record.tenant_id, record.candidate_id, record.template_id, record.attempt
    )
    if record.seed != expected_seed or pick(record.band, record.seed) != record.scenario_id:
        return False
    in_pool = {e.scenario_id for e in record.eligibility if e.pool == record.pool}
    if not set(record.band) <= in_pool:
        return False
    has_op = any(e.pool == "operational" for e in record.eligibility)
    has_trial = any(e.pool == "field_test" for e in record.eligibility)
    use_trial = has_trial and (
        not has_op or _unit(record.seed, "pool") < record.policy.field_test_share
    )
    return record.pool == ("field_test" if use_trial else "operational")


# ---------------------------------------------------------------------------
# Loading families from the repository
# ---------------------------------------------------------------------------


def list_templates(templates_dir: Path = TEMPLATES_DIR) -> list[str]:
    return sorted(p.stem for p in templates_dir.glob("*.json"))


def _qa_passed(scenario_id: str, qa_dir: Path) -> bool:
    path = qa_dir / f"{scenario_id}.json"
    if not path.exists():
        return False
    return bool(json.loads(path.read_text(encoding="utf-8")).get("passed"))


def _baseline_runs(scenario_id: str, baselines_dir: Path) -> int:
    dist = load_distribution(scenario_id, baselines_dir)
    return len(dist.runs) if dist else 0


def load_family(
    template_id: str,
    *,
    root: Path = REPO_ROOT,
    templates_dir: Path = TEMPLATES_DIR,
    qa_dir: Path | None = None,
    baselines_dir: Path = BASELINES_DIR,
) -> TemplateFamily:
    """The parent and every published variant of a template. Raises ``KeyError`` for an
    unknown template id (ids are matched against the catalogue, never used as a raw path)."""
    if template_id not in list_templates(templates_dir):
        raise KeyError(template_id)
    # VARIANT_QA_DIR is this same path under REPO_ROOT.
    qa = qa_dir if qa_dir is not None else root / VARIANT_QA_DIR.relative_to(REPO_ROOT)
    template = load_template(template_id, templates_dir)
    parent = load_parent_config(template, root)
    forms = [
        FormInfo(
            scenario_id=template.parent_scenario_id,
            domain_pack=parent_spec(template, parent).domain_pack,
            is_parent=True,
            qa_passed=True,
            baseline_runs=_baseline_runs(template.parent_scenario_id, baselines_dir),
        )
    ]
    for path in sorted((root / "data" / "scenarios").glob("*/configs/*.json")):
        cfg = json.loads(path.read_text(encoding="utf-8"))
        aig = cfg.get("aig")
        if not aig:
            continue
        spec = VariantSpec.model_validate(aig["spec"])
        if spec.template_id != template_id:
            continue
        sid = cfg["scenario_id"]
        forms.append(
            FormInfo(
                scenario_id=sid,
                domain_pack=spec.domain_pack,
                qa_passed=_qa_passed(sid, qa),
                baseline_runs=_baseline_runs(sid, baselines_dir),
            )
        )
    return TemplateFamily(
        template_id=template_id, parent_scenario_id=template.parent_scenario_id, forms=forms
    )
