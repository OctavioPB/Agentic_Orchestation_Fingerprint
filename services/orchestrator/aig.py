"""Automatic item generation (AIG) for scenario variants (Sprint 18, ADR-014).

A scenario **template** (``data/scenarios/templates/<id>.json``) declares two kinds of
variables over a published parent scenario (RESEARCH.md §4.6):

* **surface variables** — a *domain pack* that renames the schema's tables and columns
  (retail → logistics, streaming, hospitality). They change what the candidate reads, not
  what they must do, so they should not change difficulty;
* **radicals** — variables expected to change difficulty: when the chaos fault lands, which
  scripted agent faults are active, and how many agent turns later they fire.

``generate_variant`` is deterministic: the same template and spec always give the same
files, config and ``scenario_id``. Renaming is applied consistently to the workspace (seed,
pipeline, README), the fault script and the outcome checks; each fault's hallucination is
re-derived from the renamed identifier with the same *kind* of mistake as the parent (word
swap, suffix swap, case folding, a dropped or added plural), so the fault keeps its meaning.

Identifiers come in kinds, because a template is not always a database: SQL ``tables`` and
``columns`` (Corrupted Warehouse), and Kafka ``topics``, Qdrant ``collections``, Airflow
``dag_ids``, Kafka ``consumer_groups``, Python ``symbols`` and prose ``phrases`` (Silent
Pipeline, Sprint 23).
Every kind is renamed the same way; QA validates each against its own naming rules.

A variant is a new, immutable scenario version (CLAUDE.md rule 5): personas are untouched,
and the variant needs its own AI-solo baseline before ``efficiency_ratio`` is scored
(rule 4). Nothing here calls an LLM; the optional reviewer lives in ``aig_qa``.

CLI::

    python -m services.orchestrator.aig generate --template corrupted_warehouse --n 4
    python -m services.orchestrator.aig generate --template corrupted_warehouse --n 4 --write
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import itertools
import json
import random
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, model_validator

if TYPE_CHECKING:
    from services.evaluator.difficulty import VariantRadicals

AIG_VERSION = "aig-1"
REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "data" / "scenarios" / "templates"
VARIANT_CONFIGS_DIR = REPO_ROOT / "data" / "scenarios" / "aig" / "configs"
VARIANT_QA_DIR = REPO_ROOT / "data" / "scenarios" / "aig" / "qa"
VARIANT_WORKSPACES_DIR = REPO_ROOT / "services" / "sandbox" / "variants"
_TEXT_SUFFIXES = {".py", ".md", ".txt", ".sql", ".json", ".log", ".cfg", ".toml", ".yaml"}


# ---------------------------------------------------------------------------
# Template
# ---------------------------------------------------------------------------


IdentifierKind = Literal[
    "tables",
    "columns",
    "topics",
    "collections",
    "dag_ids",
    "consumer_groups",
    "symbols",
    "phrases",
]
# ``phrases`` are prose spans that name the domain ("the orchid agent response topic") and
# would otherwise survive a rename of every identifier they describe.
IDENTIFIER_KINDS: tuple[IdentifierKind, ...] = (
    "tables",
    "columns",
    "topics",
    "collections",
    "dag_ids",
    "consumer_groups",
    "symbols",
    "phrases",
)


class Identifiers(BaseModel):
    tables: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    topics: list[str] = Field(default_factory=list)
    collections: list[str] = Field(default_factory=list)
    dag_ids: list[str] = Field(default_factory=list)
    consumer_groups: list[str] = Field(default_factory=list)
    symbols: list[str] = Field(default_factory=list)
    phrases: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self) -> Identifiers:
        names = self.all()
        if len(names) != len(set(names)):
            raise ValueError("an identifier is declared twice")
        return self

    def all(self) -> list[str]:
        return [name for kind in IDENTIFIER_KINDS for name in getattr(self, kind)]

    def kind_of(self, name: str) -> IdentifierKind:
        for kind in IDENTIFIER_KINDS:
            if name in getattr(self, kind):
                return kind
        raise KeyError(name)


class DomainPack(BaseModel):
    pack_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    description: str = ""
    renames: dict[str, str] = Field(default_factory=dict)


class RadicalSpace(BaseModel):
    chaos_trigger_at_sec: list[int] = Field(min_length=1)
    fault_sets: list[list[str]] = Field(min_length=1)
    fault_turn_offsets: list[int] = Field(default_factory=lambda: [0])


class ScenarioTemplate(BaseModel):
    template_id: str
    version: str
    parent_scenario_id: str
    workspace_source: str
    seed_script: str | None = None
    seed_database: str | None = None
    candidate_facing: list[str] = Field(default_factory=list)
    identifiers: Identifiers
    domain_packs: list[DomainPack] = Field(min_length=1)
    radicals: RadicalSpace

    @model_validator(mode="after")
    def _check(self) -> ScenarioTemplate:
        known = set(self.identifiers.all())
        ids = [p.pack_id for p in self.domain_packs]
        if len(ids) != len(set(ids)):
            raise ValueError("pack_id values must be unique")
        for pack in self.domain_packs:
            unknown = set(pack.renames) - known
            if unknown:
                raise ValueError(f"pack {pack.pack_id} renames undeclared identifiers {unknown}")
        return self

    def pack(self, pack_id: str) -> DomainPack:
        for p in self.domain_packs:
            if p.pack_id == pack_id:
                return p
        raise KeyError(pack_id)


def load_template(template_id: str, templates_dir: Path = TEMPLATES_DIR) -> ScenarioTemplate:
    path = templates_dir / f"{template_id}.json"
    return ScenarioTemplate.model_validate_json(path.read_text(encoding="utf-8"))


def load_parent_config(template: ScenarioTemplate, root: Path = REPO_ROOT) -> dict[str, Any]:
    found = sorted(
        (root / "data" / "scenarios").glob(f"*/configs/{template.parent_scenario_id}.json")
    )
    if not found:
        raise FileNotFoundError(template.parent_scenario_id)
    return json.loads(found[0].read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Variant spec
# ---------------------------------------------------------------------------


class VariantSpec(BaseModel):
    template_id: str
    template_version: str
    domain_pack: str
    chaos_trigger_at_sec: int
    fault_set: list[str]
    fault_turn_offset: int = 0

    def key(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:8]


def parent_spec(template: ScenarioTemplate, parent: Mapping[str, Any]) -> VariantSpec:
    """The spec that reproduces the parent scenario (used as the reference form)."""
    faults = (parent.get("agent_fault_script") or {}).get("faults", [])
    return VariantSpec(
        template_id=template.template_id,
        template_version=template.version,
        domain_pack=next(
            (p.pack_id for p in template.domain_packs if not p.renames),
            template.domain_packs[0].pack_id,
        ),
        chaos_trigger_at_sec=int(parent["chaos_config"]["trigger_at_sec"]),
        fault_set=[f["fault_id"] for f in faults],
        fault_turn_offset=0,
    )


def enumerate_specs(template: ScenarioTemplate) -> list[VariantSpec]:
    r = template.radicals
    return [
        VariantSpec(
            template_id=template.template_id,
            template_version=template.version,
            domain_pack=pack.pack_id,
            chaos_trigger_at_sec=t,
            fault_set=list(fs),
            fault_turn_offset=off,
        )
        for pack, t, fs, off in itertools.product(
            template.domain_packs, r.chaos_trigger_at_sec, r.fault_sets, r.fault_turn_offsets
        )
    ]


def sample_specs(
    template: ScenarioTemplate, n: int, seed: int, exclude: VariantSpec | None = None
) -> list[VariantSpec]:
    """``n`` distinct specs, covering every domain pack before repeating one."""
    rng = random.Random(seed)
    pool = [s for s in enumerate_specs(template) if exclude is None or s != exclude]
    rng.shuffle(pool)
    by_pack: dict[str, list[VariantSpec]] = {}
    for s in pool:
        by_pack.setdefault(s.domain_pack, []).append(s)
    out: list[VariantSpec] = []
    while len(out) < n and any(by_pack.values()):
        for pack in sorted(by_pack):
            if by_pack[pack] and len(out) < n:
                out.append(by_pack[pack].pop())
    return out


# ---------------------------------------------------------------------------
# Renaming and fault transforms
# ---------------------------------------------------------------------------


def rename_text(text: str, renames: Mapping[str, str]) -> str:
    """Whole-identifier, case-sensitive renaming (longest names first)."""
    if not renames:
        return text
    names = sorted(renames, key=len, reverse=True)
    alternation = "|".join(map(re.escape, names))
    pattern = re.compile(rf"(?<![A-Za-z0-9_])({alternation})(?![A-Za-z0-9_])")
    return pattern.sub(lambda m: renames[m.group(1)], text)


TransformKind = Literal[
    "identity",
    "swap_words",
    "suffix",
    "case_fold",
    "pluralize",
    "singularize",
    "kept",
    "unsupported",
]


class Transform(BaseModel):
    kind: TransformKind
    old_suffix: str | None = None
    new_suffix: str | None = None


def infer_transform(target: str, replacement: str) -> Transform:
    """Name the kind of mistake a hallucinated identifier makes, so it can be replayed."""
    if target == replacement:
        return Transform(kind="identity")
    if target.lower() == replacement and target != replacement:
        return Transform(kind="case_fold")
    # Plural mistakes (topic ``agent_response`` -> ``agent_responses``, collection
    # ``orchid_interactions`` -> ``orchid_interaction``) are checked before the suffix swap,
    # which would read them as a one-off word swap that no renamed name can repeat.
    if replacement == f"{target}s" and not target.endswith("s"):
        return Transform(kind="pluralize")
    if target.endswith("s") and not target.endswith("ss") and replacement == target[:-1]:
        return Transform(kind="singularize")
    t, r = target.split("_"), replacement.split("_")
    if len(t) == 2 and r == [t[1], t[0]]:
        return Transform(kind="swap_words")
    if len(t) >= 2 and len(r) == len(t) and t[:-1] == r[:-1]:
        return Transform(kind="suffix", old_suffix=t[-1], new_suffix=r[-1])
    return Transform(kind="unsupported")


def apply_transform(transform: Transform, target: str) -> str | None:
    """The same mistake made on ``target``; ``None`` when it cannot be made."""
    parts = target.split("_")
    if transform.kind == "identity":
        return target
    if transform.kind == "case_fold":
        return target.lower() if target.lower() != target else None
    if transform.kind == "pluralize":
        return f"{target}s" if not target.endswith("s") else None
    if transform.kind == "singularize":
        return target[:-1] if target.endswith("s") and not target.endswith("ss") else None
    if transform.kind == "swap_words":
        return f"{parts[1]}_{parts[0]}" if len(parts) == 2 else None
    if transform.kind == "suffix":
        if len(parts) >= 2 and parts[-1] == transform.old_suffix:
            return "_".join([*parts[:-1], str(transform.new_suffix)])
        return None
    return None


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


class FaultRewrite(BaseModel):
    fault_id: str
    transform: TransformKind
    target: str
    replacement: str | None  # None = the mistake could not be replayed (QA blocks)


class GeneratedVariant(BaseModel):
    scenario_id: str
    spec: VariantSpec
    renames: dict[str, str]
    fault_rewrites: list[FaultRewrite]
    config: dict[str, Any]
    files: dict[str, str]  # path relative to the workspace → content
    content_hash: str


def variant_scenario_id(template: ScenarioTemplate, spec: VariantSpec) -> str:
    return f"{template.parent_scenario_id}_aig_{spec.key()}"


def read_workspace(template: ScenarioTemplate, root: Path = REPO_ROOT) -> dict[str, str]:
    base = root / template.workspace_source
    return {
        p.relative_to(base).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(base.rglob("*"))
        if p.is_file() and p.suffix in _TEXT_SUFFIXES and "__pycache__" not in p.parts
    }


def generate_variant(
    template: ScenarioTemplate,
    spec: VariantSpec,
    parent: Mapping[str, Any],
    workspace: Mapping[str, str],
) -> GeneratedVariant:
    renames = dict(template.pack(spec.domain_pack).renames)
    scenario_id = variant_scenario_id(template, spec)
    config = copy.deepcopy(dict(parent))

    # Faults: keep the active set, shift triggers, replay each mistake on the new name.
    rewrites: list[FaultRewrite] = []
    script = config.get("agent_fault_script")
    if script:
        kept = []
        for fault in script["faults"]:
            if fault["fault_id"] not in spec.fault_set:
                continue
            mut = fault["mutation"]
            transform = infer_transform(mut["target"], mut["replacement"])
            new_target = renames.get(mut["target"], mut["target"])
            new_replacement = (
                mut["replacement"]
                if new_target == mut["target"]
                else apply_transform(transform, new_target)
            )
            rewrites.append(
                FaultRewrite(
                    fault_id=fault["fault_id"],
                    # A target the pack does not rename keeps the parent's mistake verbatim.
                    transform="kept" if new_target == mut["target"] else transform.kind,
                    target=new_target,
                    replacement=new_replacement,
                )
            )
            fault = copy.deepcopy(fault)
            text_map = dict(renames)
            if new_replacement is not None and new_target != mut["target"]:
                text_map[mut["replacement"]] = new_replacement
            fault["description"] = rename_text(fault.get("description", ""), text_map)
            fault["mutation"] = {
                **mut,
                "target": new_target,
                "replacement": new_replacement or mut["replacement"],
            }
            fault["trigger"] = {
                **fault.get("trigger", {}),
                "min_agent_turn": int(fault.get("trigger", {}).get("min_agent_turn", 1))
                + spec.fault_turn_offset,
            }
            kept.append(fault)
        script["faults"] = kept
        script["version"] = f"{script['version']}+aig.{spec.key()}"

    checks = config.get("outcome_checks")
    if checks:
        for check in checks["checks"]:
            check["command"] = [rename_text(c, renames) for c in check["command"]]
            check["description"] = rename_text(check.get("description", ""), renames)
        checks["version"] = f"{checks['version']}+aig.{spec.key()}"

    config.update(
        scenario_id=scenario_id,
        name=f"{parent['name']} ({spec.domain_pack} variant)",
        version=f"{parent['version']}-aig",
        description=rename_text(parent["description"], renames),
        workspace_dir=f"variants/{scenario_id}",
        ai_solo_baseline_path=(f"data/scenarios/agents/baseline/{scenario_id}_ai_solo_runs.json"),
        scenario_env={**parent.get("scenario_env", {}), "SCENARIO_ID": scenario_id},
    )
    config["chaos_config"] = {**parent["chaos_config"], "trigger_at_sec": spec.chaos_trigger_at_sec}
    files = {path: rename_text(text, renames) for path, text in workspace.items()}
    config["aig"] = {
        "generator_version": AIG_VERSION,
        "template_id": template.template_id,
        "template_version": template.version,
        "parent_scenario_id": template.parent_scenario_id,
        "spec": spec.model_dump(),
        "renames": renames,
    }
    digest = hashlib.sha256(
        json.dumps({"config": config, "files": files}, sort_keys=True).encode()
    ).hexdigest()
    config["aig"]["content_sha256"] = digest
    return GeneratedVariant(
        scenario_id=scenario_id,
        spec=spec,
        renames=renames,
        fault_rewrites=rewrites,
        config=config,
        files=files,
        content_hash=digest,
    )


# ---------------------------------------------------------------------------
# Publication (immutable)
# ---------------------------------------------------------------------------


class VariantExistsError(RuntimeError):
    pass


def write_variant(
    variant: GeneratedVariant,
    qa_report_json: str,
    *,
    configs_dir: Path = VARIANT_CONFIGS_DIR,
    qa_dir: Path = VARIANT_QA_DIR,
    workspaces_dir: Path = VARIANT_WORKSPACES_DIR,
) -> Path:
    """Publish a variant. Same id + same content is a no-op; different content raises
    (a published scenario version never changes — CLAUDE.md rule 5)."""
    config_path = configs_dir / f"{variant.scenario_id}.json"
    if config_path.exists():
        existing = json.loads(config_path.read_text(encoding="utf-8"))
        if existing.get("aig", {}).get("content_sha256") == variant.content_hash:
            return config_path
        raise VariantExistsError(f"{variant.scenario_id} exists with different content")
    ws = workspaces_dir / variant.scenario_id
    for rel, text in variant.files.items():
        out = ws / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="\n")
    qa_dir.mkdir(parents=True, exist_ok=True)
    (qa_dir / f"{variant.scenario_id}.json").write_text(qa_report_json + "\n", encoding="utf-8")
    configs_dir.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps(variant.config, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return config_path


# ---------------------------------------------------------------------------
# Radicals of published scenarios (for the difficulty model)
# ---------------------------------------------------------------------------


def load_variant_radicals(
    root: Path = REPO_ROOT, templates_dir: Path = TEMPLATES_DIR
) -> list[VariantRadicals]:
    """Every published variant and the parent of each template it came from."""
    from services.evaluator.difficulty import VariantRadicals  # noqa: PLC0415

    out: list[VariantRadicals] = []
    templates: set[str] = set()
    for path in sorted((root / "data" / "scenarios").glob("*/configs/*.json")):
        cfg = json.loads(path.read_text(encoding="utf-8"))
        aig = cfg.get("aig")
        if not aig:
            continue
        spec = VariantSpec.model_validate(aig["spec"])
        templates.add(spec.template_id)
        out.append(
            VariantRadicals(
                scenario_id=cfg["scenario_id"],
                template_id=spec.template_id,
                domain_pack=spec.domain_pack,
                chaos_trigger_at_sec=spec.chaos_trigger_at_sec,
                n_faults=len(spec.fault_set),
                fault_turn_offset=spec.fault_turn_offset,
            )
        )
    for tid in sorted(templates):
        template = load_template(tid, templates_dir)
        parent = load_parent_config(template, root)
        ps = parent_spec(template, parent)
        out.append(
            VariantRadicals(
                scenario_id=template.parent_scenario_id,
                template_id=tid,
                domain_pack=ps.domain_pack,
                chaos_trigger_at_sec=ps.chaos_trigger_at_sec,
                n_faults=len(ps.fault_set),
                fault_turn_offset=0,
                is_parent=True,
            )
        )
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _main(argv: list[str] | None = None) -> int:
    from services.orchestrator.aig_qa import review_variant  # noqa: PLC0415

    ap = argparse.ArgumentParser(prog="python -m services.orchestrator.aig")
    sub = ap.add_subparsers(dest="cmd", required=True)
    gen = sub.add_parser("generate", help="generate, QA and optionally publish variants")
    gen.add_argument("--template", required=True)
    gen.add_argument("--n", type=int, default=4)
    gen.add_argument("--seed", type=int, default=18)
    gen.add_argument("--write", action="store_true", help="publish variants that pass QA")
    args = ap.parse_args(argv)

    template = load_template(args.template)
    parent = load_parent_config(template)
    workspace = read_workspace(template)
    specs = sample_specs(template, args.n, args.seed, exclude=parent_spec(template, parent))
    failed = 0
    for spec in specs:
        variant = generate_variant(template, spec, parent, workspace)
        report = review_variant(template, variant, parent, workspace)
        status = "PASS" if report.passed else "BLOCKED"
        print(
            f"{status} {variant.scenario_id} pack={spec.domain_pack} "
            f"chaos={spec.chaos_trigger_at_sec}s faults={','.join(spec.fault_set)} "
            f"offset={spec.fault_turn_offset}"
        )
        for f in report.findings:
            print(f"    [{f.severity}] {f.check}: {f.message}")
        if not report.passed:
            failed += 1
        elif args.write:
            print(f"    wrote {write_variant(variant, report.model_dump_json(indent=2))}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())
