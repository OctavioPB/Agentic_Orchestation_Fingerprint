"""Form assignment policy (Sprint 26, ADR-022): eligibility, randomization, exposure balance."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from services.evaluator.baseline import AiSoloDistribution, AiSoloRun, distribution_path
from services.evaluator.difficulty import DifficultyModel, FormComparison, FormsReport
from services.orchestrator.aig import (
    VariantSpec,
    generate_variant,
    load_parent_config,
    load_template,
    read_workspace,
    write_variant,
)
from services.orchestrator.assignment import (
    AssignmentPolicy,
    AssignmentRecord,
    FormInfo,
    NoEligibleFormError,
    TemplateFamily,
    assign,
    assignment_seed,
    draw_band,
    eligibility,
    form_calibrations,
    list_templates,
    load_family,
    pick,
    verify,
)

PARENT_ID = "cw_parent"


def _family(
    *variants: tuple[str, str], baseline: int = 25, qa: bool = True, parent_runs: int = 25
) -> TemplateFamily:
    forms = [
        FormInfo(
            scenario_id=PARENT_ID,
            domain_pack="retail",
            is_parent=True,
            qa_passed=True,
            baseline_runs=parent_runs,
        )
    ]
    forms += [
        FormInfo(scenario_id=sid, domain_pack=pack, qa_passed=qa, baseline_runs=baseline)
        for sid, pack in variants
    ]
    return TemplateFamily(template_id="cw", parent_scenario_id=PARENT_ID, forms=forms)


FAMILY = _family(("v_log", "logistics"), ("v_str", "streaming"), ("v_hos", "hospitality"))
ALL_PARALLEL = {PARENT_ID: "parent", "v_log": "parallel", "v_str": "parallel", "v_hos": "parallel"}


def _assign(family: TemplateFamily = FAMILY, **kw) -> AssignmentRecord:  # type: ignore[no-untyped-def]
    args = {
        "tenant_id": "t1",
        "candidate_id": "c1",
        "history": [],
        "calibrations": ALL_PARALLEL,
        "exposure": {},
    }
    args.update(kw)
    return assign(family, **args)


def _reasons(record_or_elig) -> dict[str, str | None]:  # type: ignore[no-untyped-def]
    elig = getattr(record_or_elig, "eligibility", record_or_elig)
    return {e.scenario_id: e.reason for e in elig}


# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------


def test_operational_pool_is_parent_and_parallel_forms_only() -> None:
    cal = {PARENT_ID: "parent", "v_log": "parallel", "v_str": "undetermined"}
    elig = eligibility(FAMILY, cal, [], field_test=False)
    by_id = {e.scenario_id: e for e in elig}
    assert by_id[PARENT_ID].pool == "operational"
    assert by_id["v_log"].pool == "operational"
    assert by_id["v_str"].reason == "not_yet_parallel"
    # Missing from the report = never calibrated.
    assert by_id["v_hos"].calibration == "not_calibrated"
    assert by_id["v_hos"].reason == "not_yet_parallel"


def test_field_test_mode_opens_uncalibrated_forms_but_never_different_ones() -> None:
    cal = {PARENT_ID: "parent", "v_log": "different", "v_str": "undetermined"}
    by_id = {e.scenario_id: e for e in eligibility(FAMILY, cal, [], field_test=True)}
    assert by_id["v_str"].pool == "field_test"
    assert by_id["v_hos"].pool == "field_test"
    assert by_id["v_log"].reason == "different_difficulty"
    for _ in range(3):
        for c in range(200):
            rec = _assign(calibrations=cal, field_test=True, candidate_id=f"c{c}")
            assert rec.scenario_id != "v_log"


def test_forms_without_qa_or_baseline_are_excluded_with_a_reason() -> None:
    fam = _family(("v_log", "logistics"), baseline=19)
    assert _reasons(eligibility(fam, ALL_PARALLEL, [], field_test=True))["v_log"] == (
        "no_ai_solo_baseline"
    )
    fam = _family(("v_log", "logistics"), qa=False)
    assert _reasons(eligibility(fam, ALL_PARALLEL, [], field_test=True))["v_log"] == (
        "qa_not_passed"
    )


def test_parent_without_baseline_is_not_assignable() -> None:
    # Rule 4: efficiency needs AI-solo runs of the same form, parent included.
    fam = _family(parent_runs=0)
    with pytest.raises(NoEligibleFormError) as exc:
        _assign(fam)
    assert _reasons(exc.value.eligibility)[PARENT_ID] == "no_ai_solo_baseline"


def test_retakes_never_repeat_a_form_or_a_domain_pack() -> None:
    fam = _family(("v_log", "logistics"), ("v_log2", "logistics"), ("v_str", "streaming"))
    cal = {**ALL_PARALLEL, "v_log2": "parallel"}
    reasons = _reasons(eligibility(fam, cal, ["v_log"], field_test=False))
    assert reasons["v_log"] == "already_taken"
    assert reasons["v_log2"] == "seen_domain_pack"
    assert reasons["v_str"] is None and reasons[PARENT_ID] is None
    loose = AssignmentPolicy(avoid_seen_packs=False)
    assert (
        _reasons(eligibility(fam, cal, ["v_log"], field_test=False, policy=loose))["v_log2"] is None
    )
    for c in range(100):
        rec = _assign(fam, calibrations=cal, history=["v_log"], candidate_id=f"c{c}")
        assert rec.scenario_id in {PARENT_ID, "v_str"}
        assert rec.attempt == 1


def test_history_outside_the_family_does_not_count_as_an_attempt() -> None:
    rec = _assign(history=["scenario_silent_pipeline_v2"])
    assert rec.attempt == 0
    assert _assign(history=["v_log", "v_log"]).attempt == 1  # duplicates count once


def test_no_eligible_form_raises_with_every_reason() -> None:
    fam = _family()
    with pytest.raises(NoEligibleFormError) as exc:
        _assign(fam, history=[PARENT_ID])
    assert _reasons(exc.value.eligibility) == {PARENT_ID: "already_taken"}


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def test_assignment_is_deterministic_and_varies_across_candidates() -> None:
    assert _assign() == _assign()
    chosen = {_assign(candidate_id=f"c{i}").scenario_id for i in range(40)}
    assert chosen == {PARENT_ID, "v_log", "v_str", "v_hos"}
    assert _assign().seed == assignment_seed(AssignmentPolicy(), "t1", "c1", "cw", 0)
    # The tenant is part of the seed: candidate ids are only unique within a tenant.
    seeds = {_assign(tenant_id=f"t{i}").seed for i in range(5)}
    assert len(seeds) == 5


def test_band_keeps_only_the_least_exposed_forms() -> None:
    exposure = {PARENT_ID: 10, "v_log": 3, "v_str": 4, "v_hos": 9}
    assert draw_band(list(exposure), exposure, 1) == ["v_log", "v_str"]
    assert draw_band(list(exposure), exposure, 0) == ["v_log"]
    assert draw_band([], exposure, 1) == []
    rec = _assign(exposure=exposure, policy=AssignmentPolicy(balance_slack=0))
    assert rec.scenario_id == "v_log" and rec.band == ["v_log"]


def test_sequential_assignment_keeps_exposure_balanced() -> None:
    for slack in (0, 1, 2):
        policy = AssignmentPolicy(balance_slack=slack)
        exposure: Counter[str] = Counter()
        for c in range(400):
            rec = _assign(candidate_id=f"c{c}", exposure=exposure, policy=policy)
            exposure[rec.scenario_id] += 1
        counts = [exposure[f.scenario_id] for f in FAMILY.forms]
        assert max(counts) - min(counts) <= slack + 1, (slack, counts)


def test_draw_within_the_band_is_close_to_uniform() -> None:
    # With no exposure differences every form is in the band; each should get ~1/4.
    counts = Counter(_assign(candidate_id=f"c{i}").scenario_id for i in range(4000))
    for sid in ALL_PARALLEL:
        assert 0.21 < counts[sid] / 4000 < 0.29, counts


def test_assignment_does_not_depend_on_anything_about_the_candidate_but_the_id() -> None:
    # Two halves of the candidate pool (e.g. split by any attribute correlated with the
    # id ordering) receive the forms in the same proportions: random assignment is what
    # justifies the equivalent-groups linking assumption.
    first = Counter(_assign(candidate_id=f"c{i}").scenario_id for i in range(2000))
    second = Counter(_assign(candidate_id=f"c{i}").scenario_id for i in range(2000, 4000))
    for sid in ALL_PARALLEL:
        assert abs(first[sid] - second[sid]) / 2000 < 0.05


def test_field_test_share_is_respected() -> None:
    cal = {PARENT_ID: "parent", "v_log": "parallel", "v_str": "not_calibrated", "v_hos": None}
    cal = {k: v for k, v in cal.items() if v}
    for share in (0.0, 0.2, 0.5):
        policy = AssignmentPolicy(field_test_share=share)
        recs = [
            _assign(calibrations=cal, field_test=True, candidate_id=f"c{i}", policy=policy)
            for i in range(3000)
        ]
        trial = sum(r.pool == "field_test" for r in recs) / len(recs)
        assert abs(trial - share) < 0.03, (share, trial)
        assert all((r.pool == "field_test") == (r.scenario_id in {"v_str", "v_hos"}) for r in recs)


def test_only_field_test_forms_left_uses_them_regardless_of_share() -> None:
    cal = {PARENT_ID: "parent"}
    rec = _assign(
        calibrations=cal,
        field_test=True,
        history=[PARENT_ID],
        policy=AssignmentPolicy(field_test_share=0.0),
    )
    assert rec.pool == "field_test" and rec.calibration == "not_calibrated"
    with pytest.raises(NoEligibleFormError):
        _assign(calibrations=cal, field_test=False, history=[PARENT_ID])


def test_policy_bounds() -> None:
    with pytest.raises(ValueError):
        AssignmentPolicy(field_test_share=0.6)
    with pytest.raises(ValueError):
        AssignmentPolicy(balance_slack=-1)


# ---------------------------------------------------------------------------
# Audit record
# ---------------------------------------------------------------------------


def test_record_verifies_and_tampering_is_detected() -> None:
    cal = {PARENT_ID: "parent", "v_log": "parallel", "v_str": "not_calibrated"}
    for i in range(50):
        rec = _assign(candidate_id=f"c{i}", calibrations=cal, field_test=True)
        assert verify(rec)
        assert verify(AssignmentRecord.model_validate(rec.public() | {"exposure": {}}))
    rec = _assign(calibrations=cal, field_test=True)
    other = next(s for s in rec.band + [PARENT_ID, "v_log", "v_str"] if s != rec.scenario_id)
    assert not verify(rec.model_copy(update={"scenario_id": other}))
    assert not verify(rec.model_copy(update={"seed": "0" * 16}))
    assert not verify(rec.model_copy(update={"attempt": rec.attempt + 1}))
    assert not verify(rec.model_copy(update={"band": []}))
    flipped = "operational" if rec.pool == "field_test" else "field_test"
    assert not verify(rec.model_copy(update={"pool": flipped}))
    # A band that includes a form outside the drawn pool is rejected.
    assert not verify(rec.model_copy(update={"band": sorted(rec.band + ["v_hos"])}))


def test_a_consistently_rewritten_pool_draw_is_detected() -> None:
    # Swap an operational draw for a field-test one, keeping band and form consistent with
    # the new pool: only the recomputed pool draw (seed vs share) can catch it.
    cal = {PARENT_ID: "parent", "v_log": "parallel", "v_str": "not_calibrated"}
    rec = next(
        r
        for i in range(200)
        if (r := _assign(candidate_id=f"c{i}", calibrations=cal, field_test=True)).pool
        == "operational"
    )
    trial = [e.scenario_id for e in rec.eligibility if e.pool == "field_test"]
    forged = rec.model_copy(
        update={"pool": "field_test", "band": trial, "scenario_id": pick(trial, rec.seed)}
    )
    assert verify(rec) and not verify(forged)


def test_public_record_hides_global_exposure() -> None:
    rec = _assign(exposure={PARENT_ID: 7})
    assert rec.exposure[PARENT_ID] == 7
    assert "exposure" not in rec.public()
    assert rec.public()["scenario_id"] == rec.scenario_id


def test_pick_is_uniform_index_of_sorted_band() -> None:
    assert pick(["b", "a"], "seed") == pick(["a", "b"], "seed")


# ---------------------------------------------------------------------------
# Calibration status from the tenant's forms report
# ---------------------------------------------------------------------------


def _report(*forms: tuple[str, str]) -> FormsReport:
    return FormsReport(
        template_id="cw",
        parent_scenario_id=PARENT_ID,
        forms=[
            FormComparison(scenario_id=s, domain_pack="x", delta=None, se=None, status=st)  # type: ignore[arg-type]
            for s, st in forms
        ],
        model=DifficultyModel(
            template_id="cw", status="insufficient_data", n_variants=0, reference_pack="retail"
        ),
    )


def test_form_calibrations_come_from_the_report() -> None:
    cal = form_calibrations(FAMILY, _report(("v_log", "parallel"), ("v_str", "different")))
    assert cal == {
        PARENT_ID: "parent",
        "v_log": "parallel",
        "v_str": "different",
        "v_hos": "not_calibrated",
    }
    assert set(form_calibrations(FAMILY, None).values()) == {"parent", "not_calibrated"}


# ---------------------------------------------------------------------------
# Loading families from the repository
# ---------------------------------------------------------------------------


def test_repository_families_today_have_only_their_parents() -> None:
    assert list_templates() == ["corrupted_warehouse", "silent_pipeline"]
    fam = load_family("corrupted_warehouse")
    assert [f.scenario_id for f in fam.forms] == ["scenario_corrupted_warehouse_v2"]
    assert fam.forms[0].is_parent and fam.forms[0].domain_pack == "retail"


@pytest.mark.parametrize("bad", ["nope", "../templates/corrupted_warehouse", ""])
def test_unknown_template_ids_are_rejected(bad: str) -> None:
    with pytest.raises(KeyError):
        load_family(bad)


def _baseline(dir_: Path, scenario_id: str, runs: int) -> None:
    dist = AiSoloDistribution(
        scenario_id=scenario_id,
        checks_version="x",
        runs=[
            AiSoloRun(run_id=f"r{i}", model_id="m", duration_sec=600.0, checks={})
            for i in range(runs)
        ],
    )
    path = distribution_path(scenario_id, dir_)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dist.model_dump_json(), encoding="utf-8")


def test_published_variant_joins_its_family_with_qa_and_baseline(tmp_path: Path) -> None:
    template = load_template("corrupted_warehouse")
    parent = load_parent_config(template)
    cfg_dir = tmp_path / "data" / "scenarios" / "v2" / "configs"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "scenario_corrupted_warehouse_v2.json").write_text(
        json.dumps(parent), encoding="utf-8"
    )
    spec = VariantSpec(
        template_id="corrupted_warehouse",
        template_version=template.version,
        domain_pack="logistics",
        chaos_trigger_at_sec=1800,
        fault_set=["cw2-f1", "cw2-f2", "cw2-f3"],
    )
    variant = generate_variant(template, spec, parent, read_workspace(template))
    qa_dir = tmp_path / "data" / "scenarios" / "aig" / "qa"
    write_variant(
        variant,
        json.dumps({"passed": True}),
        configs_dir=tmp_path / "data" / "scenarios" / "aig" / "configs",
        qa_dir=qa_dir,
        workspaces_dir=tmp_path / "ws",
    )
    baselines = tmp_path / "baselines"
    _baseline(baselines, variant.scenario_id, 20)
    _baseline(baselines, "scenario_corrupted_warehouse_v2", 3)
    fam = load_family("corrupted_warehouse", root=tmp_path, baselines_dir=baselines)
    by_id = {f.scenario_id: f for f in fam.forms}
    assert by_id[variant.scenario_id].domain_pack == "logistics"
    assert by_id[variant.scenario_id].qa_passed
    assert by_id[variant.scenario_id].baseline_runs == 20
    assert by_id["scenario_corrupted_warehouse_v2"].baseline_runs == 3
    # Parent lacks a full baseline; the variant is uncalibrated → field test only.
    with pytest.raises(NoEligibleFormError):
        assign(fam, tenant_id="t", candidate_id="c", history=[], calibrations={}, exposure={})
    rec = assign(
        fam,
        tenant_id="t",
        candidate_id="c",
        history=[],
        calibrations={},
        exposure={},
        field_test=True,
    )
    assert rec.scenario_id == variant.scenario_id and rec.pool == "field_test"
    # A failed QA report keeps the variant out.
    (qa_dir / f"{variant.scenario_id}.json").write_text('{"passed": false}', encoding="utf-8")
    fam = load_family("corrupted_warehouse", root=tmp_path, baselines_dir=baselines)
    assert not {f.scenario_id: f for f in fam.forms}[variant.scenario_id].qa_passed
