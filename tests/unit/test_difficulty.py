"""Difficulty model (LLTM) and parallel forms for generated variants (Sprint 18, ADR-014)."""

from __future__ import annotations

import random

import pytest

from services.evaluator.difficulty import (
    MIN_EXTRA_VARIANTS,
    VariantRadicals,
    compare_forms,
    fit_difficulty,
    forms_reports,
    predict,
    wls,
)
from services.evaluator.mfrm import FacetElement, MfrmCalibration

PACKS = ("retail", "logistics", "streaming", "hospitality")
TRUE = {"intercept": 0.1, "chaos_earlier_10min": 0.25, "n_faults": 0.4, "fault_turn_offset": -0.15}


def _radicals(n_per_pack: int = 6, seed: int = 4) -> list[VariantRadicals]:
    rng = random.Random(seed)
    out = [
        VariantRadicals(
            scenario_id="parent",
            template_id="t",
            domain_pack="retail",
            chaos_trigger_at_sec=1800,
            n_faults=3,
            is_parent=True,
        )
    ]
    for pack in PACKS:
        for i in range(n_per_pack):
            out.append(
                VariantRadicals(
                    scenario_id=f"{pack}-{i}",
                    template_id="t",
                    domain_pack=pack,
                    chaos_trigger_at_sec=rng.choice([1200, 1800, 2400]),
                    n_faults=rng.choice([2, 3]),
                    fault_turn_offset=rng.choice([0, 2]),
                )
            )
    return out


def _true_delta(r: VariantRadicals, pack_effects: dict[str, float]) -> float:
    return (
        TRUE["intercept"]
        + TRUE["chaos_earlier_10min"] * (1800 - r.chaos_trigger_at_sec) / 600
        + TRUE["n_faults"] * r.n_faults
        + TRUE["fault_turn_offset"] * r.fault_turn_offset
        + pack_effects.get(r.domain_pack, 0.0)
    )


def _measures(radicals, se=0.08, noise=True, pack_effects=None, seed=9):  # type: ignore[no-untyped-def]
    rng = random.Random(seed)
    pe = pack_effects or {}
    return {
        r.scenario_id: (_true_delta(r, pe) + (rng.gauss(0, se) if noise else 0.0), se)
        for r in radicals
    }


def _coef(model, name):  # type: ignore[no-untyped-def]
    return next(c for c in model.coefficients if c.name == name)


def test_wls_is_exact_on_noiseless_data() -> None:
    x = [[1, 0], [1, 1], [1, 2], [1, 3]]
    y = [1.0, 3.0, 5.0, 7.0]
    beta, cov, q = wls(x, y, [1, 1, 1, 1])  # type: ignore[misc]
    assert beta == pytest.approx([1.0, 2.0])
    assert q == pytest.approx(0.0, abs=1e-12)
    assert cov[0][0] > 0
    assert wls([[1, 2], [2, 4], [3, 6]], [1, 2, 3], [1, 1, 1]) is None  # singular


def test_lltm_recovers_radical_effects_and_finds_no_surface_effect() -> None:
    rs = _radicals()
    model = fit_difficulty("t", rs, _measures(rs))
    assert model.status == "fitted"
    assert model.reference_pack == "retail"
    for name, value in TRUE.items():
        c = _coef(model, name)
        assert c.ci_low <= value <= c.ci_high, (name, c)
    assert model.flagged_packs == []


def test_lltm_flags_a_domain_pack_that_changes_difficulty() -> None:
    rs = _radicals()
    model = fit_difficulty("t", rs, _measures(rs, pack_effects={"streaming": 0.8}))
    assert model.flagged_packs == ["streaming"]
    assert _coef(model, "pack:streaming").estimate == pytest.approx(0.8, abs=0.2)


def test_lltm_needs_enough_variants() -> None:
    rs = _radicals(n_per_pack=1)
    model = fit_difficulty("t", rs, _measures(rs))
    assert model.status == "insufficient_data"
    assert "needs at least" in (model.reason or "")
    assert predict(model, rs[1]) is None


def test_confounded_radicals_are_reported_as_singular() -> None:
    # n_faults moves in lockstep with the fault delay: the design cannot separate them.
    rs = [
        VariantRadicals(
            scenario_id=f"v{i}",
            template_id="t",
            domain_pack="retail",
            chaos_trigger_at_sec=1800,
            n_faults=2 + i % 2,
            fault_turn_offset=2 * (i % 2),
            is_parent=i == 0,
        )
        for i in range(3 + 3 + MIN_EXTRA_VARIANTS)
    ]
    model = fit_difficulty("t", rs, _measures(rs))
    assert model.status == "insufficient_data"
    assert "singular" in (model.reason or "")


def test_constant_radicals_are_dropped_not_fatal() -> None:
    rs = [r.model_copy(update={"fault_turn_offset": 0}) for r in _radicals()]
    model = fit_difficulty("t", rs, _measures(rs))
    assert model.status == "fitted"
    assert "fault_turn_offset" not in {c.name for c in model.coefficients}


def test_prediction_for_an_untaken_variant() -> None:
    rs = _radicals()
    model = fit_difficulty("t", rs, _measures(rs, noise=False))
    new = VariantRadicals(
        scenario_id="new",
        template_id="t",
        domain_pack="logistics",
        chaos_trigger_at_sec=1200,
        n_faults=2,
        fault_turn_offset=2,
    )
    got = predict(model, new)
    assert got is not None
    assert got[0] == pytest.approx(_true_delta(new, {}), abs=1e-6)
    assert got[1] > 0
    unknown = new.model_copy(update={"domain_pack": "aerospace"})
    assert predict(model, unknown) is None


@pytest.mark.parametrize(
    ("delta", "se", "status"),
    [(1.02, 0.05, "parallel"), (2.0, 0.1, "different"), (1.2, 0.3, "undetermined")],
)
def test_form_equivalence(delta: float, se: float, status: str) -> None:
    rs = [
        VariantRadicals(
            scenario_id="p",
            template_id="t",
            domain_pack="retail",
            chaos_trigger_at_sec=1800,
            n_faults=3,
            is_parent=True,
        ),
        VariantRadicals(
            scenario_id="v",
            template_id="t",
            domain_pack="logistics",
            chaos_trigger_at_sec=1800,
            n_faults=3,
        ),
        VariantRadicals(
            scenario_id="w",
            template_id="t",
            domain_pack="streaming",
            chaos_trigger_at_sec=1800,
            n_faults=3,
        ),
    ]
    parent, forms = compare_forms(rs, {"p": (1.0, 0.05), "v": (delta, se)})
    assert parent == "p"
    by_id = {f.scenario_id: f for f in forms}
    assert by_id["v"].status == status
    assert by_id["v"].diff_from_parent == pytest.approx(delta - 1.0)
    assert by_id["w"].status == "not_calibrated"


def test_forms_reports_read_the_mfrm_scenario_facet() -> None:
    rs = _radicals()
    measures = _measures(rs)
    cal = MfrmCalibration(
        status="exploratory",
        n_persons=500,
        n_obs=3000,
        scenarios=[
            FacetElement(element=k, measure=v[0], se=v[1], n_obs=100) for k, v in measures.items()
        ],
    )
    reports = forms_reports(rs, cal)
    assert set(reports) == {"t"}
    assert reports["t"].parent_scenario_id == "parent"
    assert reports["t"].model.status == "fitted"
    assert len(reports["t"].forms) == len(rs) - 1
    empty = forms_reports(rs, MfrmCalibration(status="insufficient_data", n_persons=10, n_obs=60))
    assert all(f.status == "not_calibrated" for f in empty["t"].forms)
    assert empty["t"].model.status == "insufficient_data"


def test_end_to_end_mfrm_then_lltm_recovers_fault_effect() -> None:
    """Candidates take one variant each (a third also take the parent, for linking); the
    MFRM puts variants on one scale and the LLTM recovers the effect of the faults."""
    from tests.unit.psychometric_sim import TRUE_BETA, _draw

    from services.evaluator.mfrm import DIMENSIONS, Observation, calibrate

    rng = random.Random(21)
    rs = [
        VariantRadicals(
            scenario_id="parent",
            template_id="t",
            domain_pack="retail",
            chaos_trigger_at_sec=1800,
            n_faults=3,
            is_parent=True,
        )
    ]
    for i, (pack, nf) in enumerate([(p, nf) for p in PACKS for nf in (2, 3)]):
        rs.append(
            VariantRadicals(
                scenario_id=f"v{i}",
                template_id="t",
                domain_pack=pack,
                chaos_trigger_at_sec=1800,
                n_faults=nf,
            )
        )
    true = {r.scenario_id: 0.6 * (r.n_faults - 2.5) for r in rs}  # 0.6 logits per fault
    obs = []
    person = 0
    for r in rs[1:]:
        for k in range(110):
            theta = rng.gauss(0, 1.0)
            taken = [r.scenario_id] + (["parent"] if k < 40 else [])
            for scen in taken:
                for item in DIMENSIONS:
                    eta = theta - true[scen] - TRUE_BETA[item]
                    obs.append(
                        Observation(
                            person=f"p{person}",
                            scenario=scen,
                            item=item,
                            rater="rules|3.0.0",
                            category=_draw(eta, rng),
                        )
                    )
            person += 1
    cal = calibrate(obs, tenant_id="t")
    assert cal.linking_design == "common_persons"
    report = forms_reports(rs, cal)["t"]
    assert report.model.status == "fitted"
    c = _coef(report.model, "n_faults")
    assert c.ci_low <= 0.6 <= c.ci_high
    assert abs(c.estimate - 0.6) < 0.25
    assert report.model.flagged_packs == []
