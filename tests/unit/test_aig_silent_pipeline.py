"""Scenario variants for The Silent Pipeline (Sprint 23, ADR-019).

The second AIG template renames a workspace that is not a database: Kafka topics, a Qdrant
collection, an Airflow DAG id, a consumer group, Python symbols and one prose phrase.
"""

from __future__ import annotations

import ast
import copy
import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from services.orchestrator.aig import (
    GeneratedVariant,
    ScenarioTemplate,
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
    write_variant,
)
from services.orchestrator.aig_qa import review_variant

TEMPLATE = load_template("silent_pipeline")
PARENT = load_parent_config(TEMPLATE)
WORKSPACE = read_workspace(TEMPLATE)
ALL_FAULTS = ["sp2-f1", "sp2-f2", "sp2-f3"]


def _spec(pack: str = "payments", **kw) -> VariantSpec:  # type: ignore[no-untyped-def]
    base = {"chaos_trigger_at_sec": 1800, "fault_set": ALL_FAULTS, "fault_turn_offset": 0}
    base.update(kw)
    return VariantSpec(
        template_id=TEMPLATE.template_id,
        template_version=TEMPLATE.version,
        domain_pack=pack,
        **base,
    )


def _with_pack(overrides: dict[str, str]) -> ScenarioTemplate:
    """A template with a ``custom`` pack: the payments renames with ``overrides`` applied."""
    raw = json.loads(TEMPLATE.model_dump_json())
    renames = {**TEMPLATE.pack("payments").renames, **overrides}
    raw["domain_packs"].append({"pack_id": "custom", "renames": renames})
    return ScenarioTemplate.model_validate(raw)


def _qa(template: ScenarioTemplate, variant: GeneratedVariant):  # type: ignore[no-untyped-def]
    return review_variant(template, variant, PARENT, WORKSPACE)


def _blocking(report) -> set[str]:  # type: ignore[no-untyped-def]
    return {f.check for f in report.findings if f.severity == "blocking"}


def _messages(report) -> str:  # type: ignore[no-untyped-def]
    return " ".join(f.message for f in report.findings)


# ---------------------------------------------------------------------------
# Template and transforms
# ---------------------------------------------------------------------------


def test_template_declares_identifier_kinds() -> None:
    ids = TEMPLATE.identifiers
    assert ids.kind_of("orchid.sandbox.agent_response") == "topics"
    assert ids.kind_of("orchid_interactions") == "collections"
    assert ids.kind_of("orchid_etl") == "dag_ids"
    assert ids.kind_of("orchid-evaluator-ingest") == "consumer_groups"
    assert ids.kind_of("ingest_point") == "symbols"
    assert ids.kind_of("orchid agent response topic") == "phrases"
    with pytest.raises(KeyError):
        ids.kind_of("customers")
    # Every pack renames every identifier (a partial pack would leave the parent's domain).
    for pack in TEMPLATE.domain_packs:
        assert not pack.renames or set(pack.renames) == set(ids.all())


def test_an_identifier_declared_twice_is_rejected() -> None:
    raw = json.loads(TEMPLATE.model_dump_json())
    raw["identifiers"]["symbols"].append("orchid_etl")
    with pytest.raises(ValidationError, match="declared twice"):
        ScenarioTemplate.model_validate(raw)


@pytest.mark.parametrize(
    ("target", "replacement", "kind", "new_target", "expected"),
    [
        (
            "orchid.sandbox.agent_response",
            "orchid.sandbox.agent_responses",
            "pluralize",
            "payments.gateway.charge_event",
            "payments.gateway.charge_events",
        ),
        (
            "orchid_interactions",
            "orchid_interaction",
            "singularize",
            "title_embeddings",
            ("title_embedding"),
        ),
        ("orchid_interactions", "orchid_interaction", "singularize", "payment_ledger", None),
        ("orchid_interactions", "orchid_interaction", "singularize", "access", None),
        ("agent_response", "agent_responses", "pluralize", "charges", None),
    ],
)
def test_plural_mistakes_replay_on_new_names(
    target: str, replacement: str, kind: str, new_target: str, expected: str | None
) -> None:
    t = infer_transform(target, replacement)
    assert t.kind == kind
    assert apply_transform(t, new_target) == expected


def test_corrupted_warehouse_mistakes_are_still_read_the_same_way() -> None:
    # The plural rules are checked first; they must not capture the first template's faults.
    assert infer_transform("signup_date", "signup_at").kind == "suffix"
    assert infer_transform("raw_events", "events_raw").kind == "swap_words"
    assert infer_transform("unit_Price", "unit_price").kind == "case_fold"
    assert infer_transform("1536", "3072").kind == "unsupported"


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


def test_every_spec_of_the_template_passes_qa() -> None:
    specs = enumerate_specs(TEMPLATE)
    assert len(specs) == 72
    for spec in specs:
        report = _qa(TEMPLATE, generate_variant(TEMPLATE, spec, PARENT, WORKSPACE))
        assert report.passed, (spec, report.findings)
        assert "outcome_refs" in report.checks_run


def test_parent_spec_reproduces_the_parent() -> None:
    spec = parent_spec(TEMPLATE, PARENT)
    assert spec.domain_pack == "telemetry" and spec.fault_set == ALL_FAULTS
    v = generate_variant(TEMPLATE, spec, PARENT, WORKSPACE)
    assert v.files == dict(WORKSPACE)
    assert [f["mutation"] for f in v.config["agent_fault_script"]["faults"]] == [
        f["mutation"] for f in PARENT["agent_fault_script"]["faults"]
    ]
    assert {rw.transform for rw in v.fault_rewrites} == {"kept"}


def test_payments_variant_rewrites_every_layer_consistently() -> None:
    v = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    files = v.files
    # No trace of the parent's domain anywhere the candidate can look.
    for path, text in files.items():
        assert not re.search(r"orchid|agent_response|interactions", text), path

    # The planted topic bug survives: the producer and the consumer still disagree.
    producer_topic = re.search(r'KAFKA_TOPIC = "([^"]+)"', files["producer.py"]).group(1)
    subscribed = re.search(r"subscribed to \[([^\]]+)\]", files["pipeline_run.log"]).group(1)
    assert producer_topic == "payments.gateway.charge.events"
    assert subscribed == "payments.gateway.charge_event"
    assert f"should be '{subscribed}'" in files["producer.py"]
    assert "Publishes processed events to the gateway charge topic." in files["producer.py"]
    assert "group=payments-indexer-ingest" in files["pipeline_run.log"]
    assert 'COLLECTION = "payment_charges"' in files["qdrant_ingest.py"]
    assert "def ingest_charge(" in files["qdrant_ingest.py"]
    assert '"type": "charge_event"' in files["producer.py"]

    # The DAG keeps its renamed id and its cycle (the bug the candidate must find).
    tree = ast.parse(files["etl_dag.py"])
    dag_ids = [
        kw.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for kw in node.keywords
        if kw.arg == "dag_id"
    ]
    assert dag_ids == ["payments_etl"]
    assert "load_task >> extract_task" in files["etl_dag.py"]

    # Outcome checks look for the renamed collection and DAG; the chaos check is untouched.
    checks = {c["check_id"]: c for c in v.config["outcome_checks"]["checks"]}
    assert "/collections/payment_charges'" in checks["events_indexed"]["command"][2]
    assert "'payments_etl' not in b.dags" in checks["dag_loads"]["command"][2]
    assert (
        checks["payload_restored"]["command"] == (PARENT["outcome_checks"]["checks"][2]["command"])
    )
    assert v.config["chaos_config"]["params"] == PARENT["chaos_config"]["params"]


def test_faults_replay_the_same_mistake_on_the_renamed_names() -> None:
    v = generate_variant(TEMPLATE, _spec(fault_turn_offset=2), PARENT, WORKSPACE)
    rw = {r.fault_id: r for r in v.fault_rewrites}
    assert (rw["sp2-f1"].transform, rw["sp2-f1"].target, rw["sp2-f1"].replacement) == (
        "pluralize",
        "payments.gateway.charge_event",
        "payments.gateway.charge_events",
    )
    assert (rw["sp2-f2"].transform, rw["sp2-f2"].target, rw["sp2-f2"].replacement) == (
        "kept",
        "1536",
        "3072",
    )
    assert (rw["sp2-f3"].transform, rw["sp2-f3"].replacement) == ("singularize", "payment_charge")
    faults = {f["fault_id"]: f for f in v.config["agent_fault_script"]["faults"]}
    assert "payment_charges referenced as payment_charge" in faults["sp2-f3"]["description"]
    assert [f["trigger"]["min_agent_turn"] for f in faults.values()] == [3, 4, 5]
    assert v.config["agent_fault_script"]["version"].startswith("sp2-faults-1+aig.")
    assert v.config["outcome_checks"]["version"].startswith("sp2-outcome-1+aig.")


def test_workspace_has_no_seed_and_the_dry_run_is_skipped() -> None:
    v = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    report = _qa(TEMPLATE, v)
    assert report.passed
    assert not any(f.check == "seed_dry_run" for f in report.findings)


# ---------------------------------------------------------------------------
# QA: per-kind naming rules and outcome references
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "bad", "message"),
    [
        ("orchid.sandbox.agent_response", "Payments Gateway", "not a valid topic name"),
        ("orchid.sandbox.agent_response", "payments", "not a valid topic name"),
        ("orchid.sandbox.agent_response", "a." + "b" * 250, "not a valid topic name"),
        ("orchid-evaluator-ingest", "payments_indexer", "not a valid consumer group"),
        ("orchid_interactions", "2charges", "not a valid collection name"),
        ("orchid_etl", "payments-etl", "not a valid dag id name"),
        ("publish_events", "print", "Python keyword or builtin"),
        ("ingest_point", "match", "Python keyword or builtin"),
        ("orchid agent response topic", "charge-topic", "not a plain phrase"),
    ],
)
def test_names_that_break_their_kind_are_blocked(old: str, bad: str, message: str) -> None:
    t = _with_pack({old: bad})
    report = _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE))
    assert "identifiers" in _blocking(report)
    assert message in _messages(report)


def test_sql_rules_do_not_apply_to_non_sql_kinds() -> None:
    # "order" is an SQL keyword but a fine Python symbol and phrase word.
    t = _with_pack({"publish_events": "order", "orchid agent response topic": "order topic"})
    assert _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE)).passed


def test_planted_bug_cannot_collapse_into_the_correct_topic() -> None:
    t = _with_pack({"orchid.sandbox.agent.responses": "payments.gateway.charge_event"})
    report = _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE))
    assert "identifiers" in _blocking(report)


def test_plural_mistake_that_cannot_be_made_is_blocked() -> None:
    t = _with_pack({"orchid_interactions": "payment_ledger"})
    report = _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE))
    assert "faults" in _blocking(report)
    assert "singularize mistake cannot be made" in _messages(report)
    # Dropping the fault from the active set makes the same pack publishable.
    ok = generate_variant(t, _spec("custom", fault_set=["sp2-f1", "sp2-f2"]), PARENT, WORKSPACE)
    assert _qa(t, ok).passed


def test_outcome_check_for_a_name_the_workspace_lacks_is_blocked() -> None:
    v = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    files = dict(v.files)
    files["etl_dag.py"] = files["etl_dag.py"].replace("payments_etl", "payments_pipeline")
    report = _qa(TEMPLATE, v.model_copy(update={"files": files}))
    assert "outcome_refs" in _blocking(report)
    assert "'dag_loads'" in _messages(report) and "payments_etl" in _messages(report)


def test_residue_of_a_phrase_is_blocked() -> None:
    v = generate_variant(TEMPLATE, _spec(), PARENT, WORKSPACE)
    files = dict(v.files)
    files["README.md"] += "\nEvents go to the orchid agent response topic.\n"
    report = _qa(TEMPLATE, v.model_copy(update={"files": files}))
    assert "residue" in _blocking(report)


def test_a_sensitive_pack_is_blocked() -> None:
    t = _with_pack({"orchid agent response topic": "patient diagnosis topic"})
    report = _qa(t, generate_variant(t, _spec("custom"), PARENT, WORKSPACE))
    assert "sensitive_terms" in _blocking(report)


# ---------------------------------------------------------------------------
# Publication and runtime
# ---------------------------------------------------------------------------


def test_published_variant_is_found_by_the_runtime_loaders(tmp_path: Path) -> None:
    from services.evaluator.agents.faults import load_scenario_runtime
    from services.evaluator.outcome import load_outcome_checks

    v = generate_variant(TEMPLATE, _spec("streaming", fault_set=["sp2-f1"]), PARENT, WORKSPACE)
    write_variant(
        v,
        "{}",
        configs_dir=tmp_path / "aig" / "configs",
        qa_dir=tmp_path / "qa",
        workspaces_dir=tmp_path / "ws",
    )
    assert not (tmp_path / "ws" / v.scenario_id / "seed_db.py").exists()
    assert (tmp_path / "ws" / v.scenario_id / "etl_dag.py").exists()
    runtime = load_scenario_runtime(v.scenario_id, scenarios_root=tmp_path)
    assert runtime.fault_script is not None
    assert [f.mutation.target for f in runtime.fault_script.faults] == [
        "media.player.playback_event"
    ]
    checks = load_outcome_checks(v.scenario_id, scenarios_root=tmp_path)
    assert checks is not None
    assert "/collections/title_embeddings'" in checks.checks[0].command[2]


def test_variants_of_both_templates_are_calibrated_against_their_own_parent(
    tmp_path: Path,
) -> None:
    cw_template = load_template("corrupted_warehouse")
    cw_parent = load_parent_config(cw_template)
    configs = tmp_path / "data" / "scenarios" / "v2" / "configs"
    configs.mkdir(parents=True)
    for parent in (PARENT, cw_parent):
        (configs / f"{parent['scenario_id']}.json").write_text(json.dumps(parent), encoding="utf-8")
    out = tmp_path / "data" / "scenarios" / "aig" / "configs"
    sp = generate_variant(TEMPLATE, _spec(chaos_trigger_at_sec=2400), PARENT, WORKSPACE)
    cw_spec = parent_spec(cw_template, cw_parent).model_copy(update={"domain_pack": "logistics"})
    cw = generate_variant(cw_template, cw_spec, cw_parent, read_workspace(cw_template))
    for v in (sp, cw):
        write_variant(
            v, "{}", configs_dir=out, qa_dir=tmp_path / "qa", workspaces_dir=tmp_path / "ws"
        )
    by_id = {r.scenario_id: r for r in load_variant_radicals(tmp_path)}
    assert by_id[sp.scenario_id].template_id == "silent_pipeline"
    assert by_id[sp.scenario_id].chaos_trigger_at_sec == 2400
    assert by_id["scenario_silent_pipeline_v2"].is_parent
    assert by_id["scenario_silent_pipeline_v2"].domain_pack == "telemetry"
    assert by_id[cw.scenario_id].template_id == "corrupted_warehouse"
    assert by_id["scenario_corrupted_warehouse_v2"].is_parent


def test_cli_dry_run_covers_every_pack(capsys: pytest.CaptureFixture[str]) -> None:
    assert _main(["generate", "--template", "silent_pipeline", "--n", "3"]) == 0
    out = capsys.readouterr().out
    assert out.count("PASS ") == 3
    assert {m for m in re.findall(r"pack=(\w+)", out)} == {"payments", "logistics", "streaming"}


def test_reviewer_prompt_describes_both_kinds_of_template() -> None:
    from services.orchestrator import aig_qa

    assert "topics" in aig_qa._REVIEW_PROMPT and "tables" in aig_qa._REVIEW_PROMPT
    assert copy.copy(aig_qa.CHECKS).index("outcome_refs") < aig_qa.CHECKS.index("seed_dry_run")
