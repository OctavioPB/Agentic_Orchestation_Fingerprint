"""Automatic item generation: variants, QA and publication (Sprint 18, ADR-014)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from services.evaluator.agents.llm_client import LLMClient, LLMResponse
from services.orchestrator.aig import (
    GeneratedVariant,
    ScenarioTemplate,
    Transform,
    VariantExistsError,
    VariantSpec,
    _main,
    apply_transform,
    enumerate_specs,
    generate_variant,
    infer_transform,
    load_parent_config,
    load_template,
    load_variant_radicals,
    parent_spec,
    read_workspace,
    rename_text,
    sample_specs,
    write_variant,
)
from services.orchestrator.aig_qa import LLMVariantReviewer, review_variant

TEMPLATE = load_template("corrupted_warehouse")
PARENT = load_parent_config(TEMPLATE)
WORKSPACE = read_workspace(TEMPLATE)


def _spec(pack: str = "logistics", **kw) -> VariantSpec:  # type: ignore[no-untyped-def]
    base = {
        "chaos_trigger_at_sec": 1800,
        "fault_set": ["cw2-f1", "cw2-f2", "cw2-f3"],
        "fault_turn_offset": 0,
    }
    base.update(kw)
    return VariantSpec(
        template_id=TEMPLATE.template_id,
        template_version=TEMPLATE.version,
        domain_pack=pack,
        **base,
    )


def _template_with(
    pack_renames: dict[str, str], extra_columns: tuple[str, ...] = ()
) -> ScenarioTemplate:
    raw = json.loads(TEMPLATE.model_dump_json())
    raw["identifiers"]["columns"] += list(extra_columns)
    raw["domain_packs"].append({"pack_id": "custom", "renames": pack_renames})
    return ScenarioTemplate.model_validate(raw)


def _qa(template: ScenarioTemplate, variant: GeneratedVariant):  # type: ignore[no-untyped-def]
    return review_variant(template, variant, PARENT, WORKSPACE)


def _blocking(report) -> set[str]:  # type: ignore[no-untyped-def]
    return {f.check for f in report.findings if f.severity == "blocking"}


# ---------------------------------------------------------------------------
# Renaming and transforms
# ---------------------------------------------------------------------------


def test_rename_is_whole_identifier_and_case_sensitive() -> None:
    renames = {"customers": "guests", "unit_Price": "nightly_Rate"}
    text = "SELECT customer_id FROM customers; -- unit_Price vs unit_price, 'customers'"
    assert rename_text(text, renames) == (
        "SELECT customer_id FROM guests; -- nightly_Rate vs unit_price, 'guests'"
    )
    assert rename_text(text, {}) == text


@pytest.mark.parametrize(
    ("target", "replacement", "kind", "new_target", "expected"),
    [
        ("signup_date", "signup_at", "suffix", "onboard_date", "onboard_at"),
        ("raw_events", "events_raw", "swap_words", "raw_plays", "plays_raw"),
        ("unit_Price", "unit_price", "case_fold", "base_Fee", "base_fee"),
        ("signup_date", "signup_at", "suffix", "joined", None),  # no suffix to swap
        ("raw_events", "events_raw", "swap_words", "raw_play_log", None),
        ("unit_Price", "unit_price", "case_fold", "lowercase", None),
    ],
)
def test_fault_mistakes_replay_on_new_names(
    target: str, replacement: str, kind: str, new_target: str, expected: str | None
) -> None:
    t = infer_transform(target, replacement)
    assert t.kind == kind
    assert apply_transform(t, new_target) == expected


def test_unrecognised_mistake_is_unsupported() -> None:
    t = infer_transform("customers", "clients")
    assert t.kind == "unsupported"
    assert apply_transform(t, "guests") is None
    assert apply_transform(Transform(kind="identity"), "x") == "x"


# ---------------------------------------------------------------------------
# Template and specs
# ---------------------------------------------------------------------------


def test_template_rejects_undeclared_renames_and_duplicate_packs() -> None:
    raw = json.loads(TEMPLATE.model_dump_json())
    raw["domain_packs"][1]["renames"]["email"] = "contact"
    with pytest.raises(ValidationError):
        ScenarioTemplate.model_validate(raw)
    raw = json.loads(TEMPLATE.model_dump_json())
    raw["domain_packs"].append(raw["domain_packs"][0])
    with pytest.raises(ValidationError):
        ScenarioTemplate.model_validate(raw)


def test_parent_spec_matches_the_published_parent() -> None:
    ps = parent_spec(TEMPLATE, PARENT)
    assert ps.domain_pack == "retail"
    assert ps.chaos_trigger_at_sec == 1800
    assert ps.fault_set == ["cw2-f1", "cw2-f2", "cw2-f3"]


def test_sampling_covers_every_pack_and_skips_the_parent() -> None:
    specs = sample_specs(TEMPLATE, 8, seed=1, exclude=parent_spec(TEMPLATE, PARENT))
    assert len(specs) == len({s.key() for s in specs}) == 8
    assert {s.domain_pack for s in specs} == {p.pack_id for p in TEMPLATE.domain_packs}
    assert parent_spec(TEMPLATE, PARENT) not in specs
    assert (
        sample_specs(TEMPLATE, 8, seed=1, exclude=None)[0]
        == sample_specs(TEMPLATE, 8, seed=1, exclude=None)[0]
    )


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


def test_generation_is_deterministic() -> None:
    a = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    b = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    assert a.content_hash == b.content_hash
    assert a.scenario_id == f"scenario_corrupted_warehouse_v2_aig_{_spec().key()}"
    assert (
        a.scenario_id
        != generate_variant(
            TEMPLATE, _spec(chaos_trigger_at_sec=1200), PARENT, WORKSPACE
        ).scenario_id
    )


def test_parent_spec_reproduces_parent_workspace_and_faults() -> None:
    v = generate_variant(TEMPLATE, parent_spec(TEMPLATE, PARENT), PARENT, WORKSPACE)
    assert v.files == dict(WORKSPACE)
    got = [
        (f["fault_id"], f["mutation"], f["trigger"])
        for f in v.config["agent_fault_script"]["faults"]
    ]
    want = [
        (f["fault_id"], f["mutation"], f["trigger"]) for f in PARENT["agent_fault_script"]["faults"]
    ]
    assert got == want


def test_logistics_variant_rewrites_everything_consistently() -> None:
    v = generate_variant(
        TEMPLATE,
        _spec(fault_set=["cw2-f1", "cw2-f2"], fault_turn_offset=2, chaos_trigger_at_sec=2400),
        PARENT,
        WORKSPACE,
    )
    faults = {f["fault_id"]: f for f in v.config["agent_fault_script"]["faults"]}
    assert set(faults) == {"cw2-f1", "cw2-f2"}
    assert faults["cw2-f1"]["mutation"]["target"] == "onboard_date"
    assert faults["cw2-f1"]["mutation"]["replacement"] == "onboard_at"
    assert faults["cw2-f2"]["mutation"]["replacement"] == "signals_raw"
    assert faults["cw2-f2"]["trigger"]["min_agent_turn"] == 3 + 2
    assert "signals_raw" in faults["cw2-f2"]["description"]
    assert "events_raw" not in faults["cw2-f2"]["description"]
    assert "raw_signals" in v.config["outcome_checks"]["checks"][0]["command"][2]
    assert v.config["chaos_config"]["trigger_at_sec"] == 2400
    assert v.config["workspace_dir"] == f"variants/{v.scenario_id}"
    assert v.config["scenario_env"]["SCENARIO_ID"] == v.scenario_id
    assert v.config["agent_persona_version"] == PARENT["agent_persona_version"]
    assert v.config["aig"]["spec"]["domain_pack"] == "logistics"
    assert "CREATE TABLE IF NOT EXISTS shippers" in v.files["seed_db.py"]
    assert "INSERT INTO raw_signals" in v.files["pipeline.py"]


# ---------------------------------------------------------------------------
# QA
# ---------------------------------------------------------------------------


def test_every_spec_of_the_shipped_template_passes_qa() -> None:
    for spec in enumerate_specs(TEMPLATE):
        report = _qa(TEMPLATE, generate_variant(TEMPLATE, spec, PARENT, WORKSPACE))
        assert report.passed, (spec, report.findings)
        assert "seed_dry_run" in report.checks_run


def test_gendered_pronoun_in_parent_is_a_warning_not_a_block() -> None:
    report = _qa(TEMPLATE, generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE))
    warnings = [f for f in report.findings if f.severity == "warning"]
    assert any(f.check == "sensitive_terms" and "his" in f.message for f in warnings)


def test_invalid_identifiers_are_blocked() -> None:
    t = _template_with({"customers": "order", "orders": "2x", "products": "parcels"})
    report = _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE))
    assert "identifiers" in _blocking(report)
    msgs = " ".join(f.message for f in report.findings)
    assert "SQL keyword" in msgs and "not a valid SQL identifier" in msgs


def test_duplicate_and_colliding_names_are_blocked() -> None:
    t = _template_with({"customers": "things", "products": "things"})
    assert "identifiers" in _blocking(
        _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE))
    )
    t = _template_with({"customers": "orders"})  # orders is kept
    assert "identifiers" in _blocking(
        _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE))
    )


def test_fault_that_cannot_be_replayed_is_blocked() -> None:
    t = _template_with({"signup_date": "joined"})
    report = _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE))
    assert "faults" in _blocking(report)


def test_hallucination_that_exists_in_the_workspace_is_blocked() -> None:
    # email → onboard_at makes cw2-f1's hallucination a real column.
    t = _template_with(
        {"signup_date": "onboard_date", "email": "onboard_at"}, extra_columns=("email",)
    )
    report = _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE))
    assert any("would be correct" in f.message for f in report.findings)


def test_timing_and_fault_coverage() -> None:
    early = _qa(
        TEMPLATE, generate_variant(TEMPLATE, _spec(chaos_trigger_at_sec=300), PARENT, WORKSPACE)
    )
    assert "timing" in _blocking(early)
    late = _qa(
        TEMPLATE, generate_variant(TEMPLATE, _spec(chaos_trigger_at_sec=3300), PARENT, WORKSPACE)
    )
    assert "timing" in _blocking(late)
    none = _qa(TEMPLATE, generate_variant(TEMPLATE, _spec(fault_set=[]), PARENT, WORKSPACE))
    assert "fault_coverage" in _blocking(none)
    unknown = _qa(
        TEMPLATE, generate_variant(TEMPLATE, _spec(fault_set=["cw2-f1", "nope"]), PARENT, WORKSPACE)
    )
    assert "fault_coverage" in _blocking(unknown)


def test_residue_compile_and_seed_failures_are_blocked() -> None:
    v = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    leaked = v.model_copy(update={"files": {**v.files, "notes.md": "see customers table"}})
    assert "residue" in _blocking(_qa(TEMPLATE, leaked))
    broken = v.model_copy(update={"files": {**v.files, "pipeline.py": "def (:\n"}})
    assert "compiles" in _blocking(_qa(TEMPLATE, broken))
    failing = v.model_copy(
        update={
            "files": {
                **v.files,
                "seed_db.py": v.files["seed_db.py"].replace(
                    "def main() -> None:", "def main() -> None:\n    raise SystemExit(3)"
                ),
            }
        }
    )
    assert "seed_dry_run" in _blocking(_qa(TEMPLATE, failing))


def test_seed_must_create_the_renamed_tables() -> None:
    v = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    stale = v.model_copy(
        update={
            "files": {
                **v.files,
                "seed_db.py": v.files["seed_db.py"].replace("parcels", "parcel_list"),
            }
        }
    )
    report = _qa(TEMPLATE, stale)
    assert any("did not create" in f.message for f in report.findings)


def test_sensitive_terms_introduced_by_a_pack_are_blocked() -> None:
    t = _template_with({"products": "casino_Chips", "unit_Price": "chip_Value"})
    report = _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE))
    assert "sensitive_terms" in _blocking(report)


class _FakeLLM(LLMClient):
    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.calls: list[dict] = []

    async def acomplete(self, messages, model, max_tokens=1024, temperature=0.7):  # type: ignore[no-untyped-def]
        self.calls.append({"messages": messages, "model": model})
        return LLMResponse(
            content=self.answer, model=model, latency_ms=1, prompt_tokens=10, completion_tokens=5
        )


def test_llm_reviewer_is_advisory() -> None:
    v = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    fake = _FakeLLM("- 'shipments' and 'parcels' are used inconsistently in the README")
    reviewer = LLMVariantReviewer(fake)
    notes = asyncio.run(reviewer.review(TEMPLATE, v))
    assert "README.md" in fake.calls[0]["messages"][1]["content"]
    report = review_variant(
        TEMPLATE, v, PARENT, WORKSPACE, reviewer_notes=notes, reviewer_model=reviewer.model
    )
    assert report.passed
    assert any(f.check == "llm_review" and f.severity == "warning" for f in report.findings)
    clean = review_variant(TEMPLATE, v, PARENT, WORKSPACE, reviewer_notes="NO ISSUES")
    assert not any(f.check == "llm_review" for f in clean.findings)
    assert "llm_review" in clean.checks_run


# ---------------------------------------------------------------------------
# Publication and discovery
# ---------------------------------------------------------------------------


def test_write_is_immutable_and_idempotent(tmp_path: Path) -> None:
    dirs = {
        "configs_dir": tmp_path / "cfg",
        "qa_dir": tmp_path / "qa",
        "workspaces_dir": tmp_path / "ws",
    }
    v = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    path = write_variant(v, "{}", **dirs)
    assert json.loads(path.read_text(encoding="utf-8"))["scenario_id"] == v.scenario_id
    assert (tmp_path / "ws" / v.scenario_id / "seed_db.py").exists()
    assert write_variant(v, "{}", **dirs) == path
    tampered = v.model_copy(update={"content_hash": "different"})
    with pytest.raises(VariantExistsError):
        write_variant(tampered, "{}", **dirs)


def test_published_variants_are_found_with_their_parent(tmp_path: Path) -> None:
    root = tmp_path
    (root / "data" / "scenarios" / "v2" / "configs").mkdir(parents=True)
    (
        root / "data" / "scenarios" / "v2" / "configs" / "scenario_corrupted_warehouse_v2.json"
    ).write_text(json.dumps(PARENT), encoding="utf-8")
    v = generate_variant(TEMPLATE, _spec(fault_set=["cw2-f1"]), PARENT, WORKSPACE)
    write_variant(
        v,
        "{}",
        configs_dir=root / "data" / "scenarios" / "aig" / "configs",
        qa_dir=root / "qa",
        workspaces_dir=root / "ws",
    )
    radicals = load_variant_radicals(root)
    by_id = {r.scenario_id: r for r in radicals}
    assert by_id[v.scenario_id].n_faults == 1
    assert by_id[v.scenario_id].domain_pack == "logistics"
    assert by_id["scenario_corrupted_warehouse_v2"].is_parent
    assert by_id["scenario_corrupted_warehouse_v2"].n_faults == 3


def test_runtime_loaders_find_a_published_variant(tmp_path: Path) -> None:
    from services.evaluator.agents.faults import load_scenario_runtime
    from services.evaluator.outcome import load_outcome_checks

    v = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    write_variant(
        v,
        "{}",
        configs_dir=tmp_path / "aig" / "configs",
        qa_dir=tmp_path / "qa",
        workspaces_dir=tmp_path / "ws",
    )
    runtime = load_scenario_runtime(v.scenario_id, scenarios_root=tmp_path)
    assert runtime.fault_script is not None
    assert runtime.fault_script.faults[0].mutation.target == "onboard_date"
    checks = load_outcome_checks(v.scenario_id, scenarios_root=tmp_path)
    assert checks is not None
    assert "raw_signals" in checks.checks[0].command[2]


def test_cli_dry_run(capsys: pytest.CaptureFixture[str]) -> None:
    assert _main(["generate", "--template", "corrupted_warehouse", "--n", "2"]) == 0
    out = capsys.readouterr().out
    assert out.count("PASS ") == 2


def test_residue_in_the_config_is_blocked() -> None:
    import copy

    v = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    config = copy.deepcopy(v.config)
    config["outcome_checks"]["checks"][0]["command"][2] = "SELECT COUNT(*) FROM raw_events;"
    report = _qa(TEMPLATE, v.model_copy(update={"config": config}))
    assert any(f.check == "residue" and "config" in f.message for f in report.findings)
