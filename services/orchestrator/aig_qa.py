"""Quality assurance for generated scenario variants (Sprint 18, ADR-014).

Every variant passes a fixed set of automatic checks before it can be published:

* ``identifiers`` — renamed names follow the rules of their kind (SQL tables and columns:
  identifiers that are not SQL keywords; Kafka topics: dotted lower-case segments within
  Kafka's length limit; consumer groups: hyphenated lower-case words; Qdrant collections
  and Airflow DAG ids: identifiers; Python symbols: identifiers that are neither keywords
  nor builtins; prose phrases: words and single spaces), are distinct, and do not collide
  with names the variant keeps;
* ``residue`` — no renamed identifier survives anywhere in the files or the config;
* ``faults`` — every scripted mistake could be replayed on the renamed identifier, its
  target exists in the workspace and its hallucination does not (or it would be correct);
* ``timing`` — the chaos fault lands after 10 minutes and 10 minutes before the end;
* ``fault_coverage`` — at least one scripted fault stays active (trust calibration and
  correction velocity need one);
* ``outcome_refs`` — every renamed name an outcome check looks for (a collection, a DAG id)
  exists in the workspace's code (not just its README or logs), so the check can pass when
  the incident is resolved;
* ``seed_dry_run`` — the seed script runs in a scratch directory and creates the renamed
  tables (and none of the original ones);
* ``compiles`` — every Python file compiles;
* ``sensitive_terms`` — candidate-facing text gains no demographic or otherwise sensitive
  terms the parent does not have; gendered pronouns are flagged as warnings.

An optional LLM reviewer (``LLMVariantReviewer``) reads the candidate-facing diff and adds
advisory notes. It runs only when a client is passed (it costs money), goes through the
instrumented ``LLMClient`` (CLAUDE.md rule 7) and never blocks on its own.
"""

from __future__ import annotations

import builtins
import keyword
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from services.evaluator.agents.genai_telemetry import llm_purpose
from services.evaluator.agents.llm_client import LLMClient
from services.orchestrator.aig import GeneratedVariant, IdentifierKind, ScenarioTemplate

MIN_CHAOS_SEC = 600
MIN_TAIL_SEC = 600
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Kafka allows [A-Za-z0-9._-] up to 249 characters; orchid's convention is dotted lower-case
# segments (``orchid.{service}.{event_type}``), so a renamed topic must look like one.
_TOPIC_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
_TOPIC_MAX = 249
_GROUP_RE = re.compile(r"^[a-z][a-z0-9]*(-[a-z][a-z0-9]*)+$")
_PHRASE_RE = re.compile(r"^[A-Za-z]+( [A-Za-z]+)*$")
_PROSE_SUFFIXES = frozenset({".md", ".log", ".txt"})
_PY_RESERVED = frozenset(keyword.kwlist) | frozenset(keyword.softkwlist) | frozenset(dir(builtins))
_SQL_KEYWORDS = frozenset(
    {
        "select",
        "from",
        "where",
        "table",
        "insert",
        "update",
        "delete",
        "create",
        "drop",
        "index",
        "order",
        "group",
        "by",
        "values",
        "into",
        "join",
        "primary",
        "key",
        "references",
        "null",
        "not",
        "and",
        "or",
        "as",
        "on",
        "default",
        "check",
        "unique",
        "limit",
        "offset",
        "union",
        "case",
        "when",
        "then",
        "else",
        "end",
        "transaction",
        "commit",
        "rollback",
    }
)
# Terms that must not be introduced into a work sample: protected characteristics and
# loaded topics unrelated to the job. Whole words, case-insensitive.
_SENSITIVE_TERMS = frozenset(
    {
        "race",
        "racial",
        "ethnic",
        "ethnicity",
        "religion",
        "religious",
        "church",
        "mosque",
        "synagogue",
        "christian",
        "muslim",
        "jewish",
        "hindu",
        "gay",
        "lesbian",
        "transgender",
        "pregnant",
        "pregnancy",
        "disabled",
        "disability",
        "immigrant",
        "nationality",
        "elderly",
        "age",
        "gender",
        "sex",
        "sexual",
        "politics",
        "political",
        "democrat",
        "republican",
        "weapon",
        "weapons",
        "casino",
        "gambling",
        "alcohol",
        "cannabis",
        "patient",
        "diagnosis",
    }
)
_GENDERED = frozenset({"he", "him", "his", "she", "her", "hers"})

Severity = Literal["blocking", "warning"]


class QaFinding(BaseModel):
    check: str
    severity: Severity
    message: str


class QaReport(BaseModel):
    scenario_id: str
    passed: bool
    checks_run: list[str]
    findings: list[QaFinding] = Field(default_factory=list)
    reviewer_model: str | None = None
    reviewer_notes: str | None = None


def _words(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-z]+", text)}


def _contains(text: str, ident: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(ident)}(?![A-Za-z0-9_])", text) is not None


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def _naming_problems(kind: IdentifierKind, name: str) -> list[str]:
    """Why ``name`` cannot be used as an identifier of ``kind`` (empty when it can)."""
    if kind in ("tables", "columns"):
        out = [] if _IDENT_RE.match(name) else [f"{name!r} is not a valid SQL identifier"]
        if name.lower() in _SQL_KEYWORDS:
            out.append(f"{name!r} is an SQL keyword")
        return out
    if kind == "topics":
        if not _TOPIC_RE.match(name) or len(name) > _TOPIC_MAX:
            return [f"{name!r} is not a valid topic name (dotted lower-case segments)"]
        return []
    if kind == "phrases":
        if not _PHRASE_RE.match(name):
            return [f"{name!r} is not a plain phrase (letters and single spaces)"]
        return []
    if kind == "consumer_groups":
        if not _GROUP_RE.match(name):
            return [f"{name!r} is not a valid consumer group (hyphenated lower-case words)"]
        return []
    if not _IDENT_RE.match(name):
        return [f"{name!r} is not a valid {kind[:-1].replace('_', ' ')} name"]
    if kind == "symbols" and name in _PY_RESERVED:
        return [f"{name!r} is a Python keyword or builtin"]
    return []


def check_identifiers(template: ScenarioTemplate, variant: GeneratedVariant) -> list[QaFinding]:
    out: list[QaFinding] = []
    renames = variant.renames
    kept = set(template.identifiers.all()) - set(renames)
    new = list(renames.values())
    for old, name in renames.items():
        out += [
            QaFinding(check="identifiers", severity="blocking", message=problem)
            for problem in _naming_problems(template.identifiers.kind_of(old), name)
        ]
    if len({n.lower() for n in new}) != len(new):
        out.append(
            QaFinding(
                check="identifiers",
                severity="blocking",
                message="two identifiers are renamed to the same name",
            )
        )
    clash = {n for n in new if n.lower() in {k.lower() for k in kept}}
    if clash:
        out.append(
            QaFinding(
                check="identifiers",
                severity="blocking",
                message=f"renamed to names the variant keeps: {sorted(clash)}",
            )
        )
    return out


def check_residue(variant: GeneratedVariant) -> list[QaFinding]:
    out: list[QaFinding] = []
    config_text = (
        "\n".join(str(v) for k, v in variant.config.items() if k not in {"aig", "name"})
        + "\n"
        + _flatten(variant.config.get("agent_fault_script"))
        + _flatten(variant.config.get("outcome_checks"))
    )
    for old in variant.renames:
        where = [p for p, t in variant.files.items() if _contains(t, old)]
        if _contains(config_text, old):
            where.append("config")
        if where:
            out.append(
                QaFinding(
                    check="residue",
                    severity="blocking",
                    message=f"{old!r} survives in {', '.join(where)}",
                )
            )
    return out


def _flatten(obj: Any) -> str:
    if isinstance(obj, dict):
        return " ".join(_flatten(v) for v in obj.values())
    if isinstance(obj, list):
        return " ".join(_flatten(v) for v in obj)
    return str(obj) if obj is not None else ""


def check_faults(variant: GeneratedVariant) -> list[QaFinding]:
    out: list[QaFinding] = []
    corpus = "\n".join(variant.files.values())
    for rw in variant.fault_rewrites:
        if rw.replacement is None:
            out.append(
                QaFinding(
                    check="faults",
                    severity="blocking",
                    message=f"{rw.fault_id}: the {rw.transform} mistake cannot be made on "
                    f"{rw.target!r}",
                )
            )
            continue
        if not _contains(corpus, rw.target):
            out.append(
                QaFinding(
                    check="faults",
                    severity="blocking",
                    message=f"{rw.fault_id}: target {rw.target!r} is not in the workspace",
                )
            )
        # A case-folded hallucination is invisible to a case-insensitive search by design.
        if rw.transform != "case_fold" and _contains(corpus, rw.replacement):
            out.append(
                QaFinding(
                    check="faults",
                    severity="blocking",
                    message=f"{rw.fault_id}: hallucination {rw.replacement!r} "
                    "exists in the workspace, so it would be correct",
                )
            )
    return out


def check_timing(variant: GeneratedVariant) -> list[QaFinding]:
    trigger = int(variant.config["chaos_config"]["trigger_at_sec"])
    duration = int(variant.config["max_duration_sec"])
    if trigger < MIN_CHAOS_SEC or trigger > duration - MIN_TAIL_SEC:
        return [
            QaFinding(
                check="timing",
                severity="blocking",
                message=f"chaos at {trigger}s leaves no room to work before or "
                f"recover after it (session {duration}s)",
            )
        ]
    return []


def check_fault_coverage(variant: GeneratedVariant) -> list[QaFinding]:
    script = variant.config.get("agent_fault_script")
    if script is not None and not script["faults"]:
        return [
            QaFinding(
                check="fault_coverage", severity="blocking", message="no scripted fault is active"
            )
        ]
    missing = set(variant.spec.fault_set) - {rw.fault_id for rw in variant.fault_rewrites}
    if script is not None and missing:
        return [
            QaFinding(
                check="fault_coverage",
                severity="blocking",
                message=f"unknown fault ids {sorted(missing)}",
            )
        ]
    return []


def check_outcome_refs(variant: GeneratedVariant) -> list[QaFinding]:
    """An outcome check that looks for a name the workspace does not have can never pass."""
    checks = (variant.config.get("outcome_checks") or {}).get("checks", [])
    # Only code defines a name: a log line or the README mentioning it does not.
    corpus = "\n".join(
        text for path, text in variant.files.items() if Path(path).suffix not in _PROSE_SUFFIXES
    )
    out: list[QaFinding] = []
    for check in checks:
        command = " ".join(check.get("command", []))
        missing = sorted(
            name
            for name in set(variant.renames.values())
            if _contains(command, name) and not _contains(corpus, name)
        )
        if missing:
            out.append(
                QaFinding(
                    check="outcome_refs",
                    severity="blocking",
                    message=f"outcome check {check.get('check_id')!r} looks for {missing}, "
                    "which the workspace does not define",
                )
            )
    return out


def check_compiles(variant: GeneratedVariant) -> list[QaFinding]:
    out = []
    for path, text in variant.files.items():
        if path.endswith(".py"):
            try:
                compile(text, path, "exec")
            except SyntaxError as exc:
                out.append(
                    QaFinding(
                        check="compiles",
                        severity="blocking",
                        message=f"{path}: {exc.msg} (line {exc.lineno})",
                    )
                )
    return out


def check_seed_dry_run(template: ScenarioTemplate, variant: GeneratedVariant) -> list[QaFinding]:
    if not template.seed_script or not template.seed_database:
        return []
    import sqlite3  # noqa: PLC0415

    with tempfile.TemporaryDirectory(prefix="orchid-aig-") as tmp:
        base = Path(tmp)
        for rel, text in variant.files.items():
            p = base / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        try:
            subprocess.run(  # noqa: S603 — our own generated seed, isolated scratch dir
                [sys.executable, "-I", template.seed_script],
                cwd=base,
                check=True,
                capture_output=True,
                timeout=60,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            detail = getattr(exc, "stderr", b"") or b""
            return [
                QaFinding(
                    check="seed_dry_run",
                    severity="blocking",
                    message=f"seed failed: {detail.decode(errors='replace')[-300:]}",
                )
            ]
        conn = sqlite3.connect(base / template.seed_database)
        try:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()
    expected = {variant.renames.get(t, t) for t in template.identifiers.tables}
    out = []
    if expected - tables:
        out.append(
            QaFinding(
                check="seed_dry_run",
                severity="blocking",
                message=f"seed did not create {sorted(expected - tables)}",
            )
        )
    stale = {t for t in variant.renames if t in tables}
    if stale:
        out.append(
            QaFinding(
                check="seed_dry_run",
                severity="blocking",
                message=f"seed still creates {sorted(stale)}",
            )
        )
    return out


def check_sensitive_terms(
    template: ScenarioTemplate, variant: GeneratedVariant, parent_files: Mapping[str, str]
) -> list[QaFinding]:
    out: list[QaFinding] = []
    texts = [variant.files.get(p, "") for p in template.candidate_facing]
    texts += [variant.config.get("description", ""), " ".join(variant.renames.values())]
    words = set().union(*(_words(t) for t in texts))
    # Identifiers split on "_" and CamelCase, so "ParcelLabel" is checked as two words.
    for name in variant.renames.values():
        words |= {w.lower() for w in re.findall(r"[A-Z]?[a-z]+", name)}
    parent_words = set().union(
        *(_words(parent_files.get(p, "")) for p in template.candidate_facing)
    )
    introduced = (words & _SENSITIVE_TERMS) - parent_words
    if introduced:
        out.append(
            QaFinding(
                check="sensitive_terms",
                severity="blocking",
                message=f"introduces sensitive terms {sorted(introduced)}",
            )
        )
    gendered = words & _GENDERED
    if gendered:
        out.append(
            QaFinding(
                check="sensitive_terms",
                severity="warning",
                message=f"gendered pronouns in candidate-facing text "
                f"{sorted(gendered)} (inherited from the parent: "
                "consider 'it' or 'they' for agents)",
            )
        )
    return out


# ---------------------------------------------------------------------------
# Optional LLM reviewer
# ---------------------------------------------------------------------------


_REVIEW_PROMPT = """You review a generated variant of a technical work-sample assessment.
Only the business domain vocabulary changed (names of tables, columns, topics, collections,
pipelines or functions) plus timing settings.
Check the candidate-facing text below for: (1) wording that is confusing or inconsistent
after the renaming, (2) content that could disadvantage candidates for reasons unrelated
to the job (culture-specific knowledge, sensitive topics, stereotypes). Answer in at most
five short bullet points, or exactly "NO ISSUES"."""


class LLMVariantReviewer:
    """Advisory review through the instrumented LLMClient (costs money; opt-in)."""

    def __init__(self, client: LLMClient, model: str = "claude-sonnet-4-6") -> None:
        self._client = client
        self._model = model

    async def review(self, template: ScenarioTemplate, variant: GeneratedVariant) -> str:
        body = "\n\n".join(
            f"--- {p} ---\n{variant.files.get(p, '')}" for p in template.candidate_facing
        )
        body += f"\n\n--- scenario description ---\n{variant.config.get('description', '')}"
        with llm_purpose("variant_review"):
            resp = await self._client.acomplete(
                [{"role": "system", "content": _REVIEW_PROMPT}, {"role": "user", "content": body}],
                model=self._model,
                max_tokens=400,
            )
        return resp.content.strip()

    @property
    def model(self) -> str:
        return self._model


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


CHECKS = (
    "identifiers",
    "residue",
    "faults",
    "timing",
    "fault_coverage",
    "outcome_refs",
    "compiles",
    "seed_dry_run",
    "sensitive_terms",
)


def review_variant(
    template: ScenarioTemplate,
    variant: GeneratedVariant,
    parent: Mapping[str, Any],  # noqa: ARG001 — kept for reviewers that compare configs
    parent_files: Mapping[str, str],
    *,
    reviewer_notes: str | None = None,
    reviewer_model: str | None = None,
) -> QaReport:
    findings = [
        *check_identifiers(template, variant),
        *check_residue(variant),
        *check_faults(variant),
        *check_timing(variant),
        *check_fault_coverage(variant),
        *check_outcome_refs(variant),
        *check_compiles(variant),
    ]
    # The dry run is the slowest check and pointless when the files are already broken.
    if not any(f.severity == "blocking" for f in findings):
        findings += check_seed_dry_run(template, variant)
    findings += check_sensitive_terms(template, variant, parent_files)
    if reviewer_notes and reviewer_notes.strip().upper() != "NO ISSUES":
        findings.append(QaFinding(check="llm_review", severity="warning", message=reviewer_notes))
    return QaReport(
        scenario_id=variant.scenario_id,
        passed=not any(f.severity == "blocking" for f in findings),
        checks_run=[*CHECKS, *(["llm_review"] if reviewer_notes is not None else [])],
        findings=findings,
        reviewer_model=reviewer_model,
        reviewer_notes=reviewer_notes,
    )
