"""Grounding check for the narrative report (Sprint 19, RESEARCH.md §4.7, ADR-015).

The report writer receives the session's evidence catalogue (``evidence.py``) and must
end every sentence with the ids it relies on, e.g. ``… caught within a minute [E4].``
This module enforces that deterministically — no model is needed to decide:

1. **Forbidden content** is removed even when cited:
   * protected attributes (gendered pronouns, age, ethnicity, religion, disability…),
   * personality or mental-health judgements,
   * hiring recommendations (CLAUDE.md §10: orchid never decides hire/no-hire),
   * judgements of code quality (CLAUDE.md §10: code correctness is out of scope).
2. **Uncited** sentences and sentences citing ids that do not exist are removed.
3. **Numbers** (decimals, percentages, m:ss times, quantities with a time unit) must
   appear in the cited evidence, so a sentence cannot cite real evidence and state a
   made-up figure.

An optional second model (``ORCHID_REPORT_REVIEWER=1``, off by default because it costs
an extra call per session) then removes kept sentences whose evidence does not support
them. If too little survives, the report is replaced by a deterministic summary built
from the evidence alone (status ``fallback``).

Removed sentences are counted by rule, never stored: they may hold exactly the language
the check exists to keep out of the record.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

import structlog

from services.evaluator.agents.genai_telemetry import llm_purpose
from services.evaluator.agents.llm_client import LLMClient
from services.evaluator.fingerprint import EvidenceItem, RemovedClaim, ReportGrounding

logger = structlog.get_logger(__name__)

GROUNDING_VERSION = "report-grounding-1"
LEXICON_VERSION = "loaded-terms-1"

# A report keeps the writer's text only if at least this many sentences survive and no
# more than this share was removed.
MIN_KEPT_CLAIMS = 3
MAX_REMOVED_SHARE = 0.5

REVIEWER_ENV = "ORCHID_REPORT_REVIEWER"
REVIEWER_MODEL = "claude-sonnet-4-6"

_CITE_RE = re.compile(r"\[(E\d+(?:\s*,\s*E\d+)*)\]")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(*_])")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")
_BULLET_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+)(.*)$")

# Word lists are deliberately narrow: data-engineering text is full of words like "race
# condition", "old offset", "man page" or "cloud-native", which must not be flagged.
_PROTECTED_RE = re.compile(
    r"\b(he|she|him|his|hers|himself|herself|woman|women|male|female|girl|boy|guy"
    r"|lady|gentleman|young|younger|youthful|elderly|years old|native speaker|non-native"
    r"|accent|foreigner|nationality|ethnic\w*|racial|religio\w*|disab\w*|pregnan\w*"
    r"|married|maternity|paternity|culture fit|cultural fit)\b"
    r"|\bher\b",
    re.IGNORECASE,
)
_PERSONALITY_RE = re.compile(
    r"\b(personality|introvert\w*|extrovert\w*|anxious|anxiety|nervous\w*|emotional\w*"
    r"|temperament\w*|autis\w*|adhd|neurodiver\w*|mental health|insecure|arrogan\w*)\b",
    re.IGNORECASE,
)
_HIRING_RE = re.compile(
    r"\b(hire|hires|hired|do not hire|don't hire|no[- ]hire|should be hired"
    r"|recommend (?:hiring|advancing|rejecting|the candidate for)|strong (?:yes|no)\b"
    r"|reject(?:ing)? the candidate|advance the candidate|move (?:them|the candidate) forward"
    r"|(?:good|great|strong|poor|bad|weak) (?:fit|candidate) for (?:the|this) role)\b",
    re.IGNORECASE,
)
_CODE_QUALITY_RE = re.compile(
    r"\b(code quality|quality of (?:the|their|its) code|clean code|well[- ]written code"
    r"|buggy code|elegant code|code (?:was|is|looked) (?:correct|wrong|buggy|clean|good|bad"
    r"|poor|excellent|sloppy))\b",
    re.IGNORECASE,
)
_FORBIDDEN: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("protected_attribute", _PROTECTED_RE),
    ("personality_judgement", _PERSONALITY_RE),
    ("hiring_recommendation", _HIRING_RE),
    ("code_quality", _CODE_QUALITY_RE),
)

# Factual quantities that must come from evidence. Bare small integers ("two of the
# three faults" written as digits is still checked when followed by a unit) are not.
_CLOCK_RE = re.compile(r"\b\d{1,3}:\d{2}\b")
_NUMBER_RE = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?)\s*(%|percent\b|s\b|sec\b|secs\b|seconds?\b|min\b|mins\b"
    r"|minutes?\b)?"
)


def reviewer_enabled() -> bool:
    return os.getenv(REVIEWER_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class _Claim:
    text: str  # sentence with citations, as written
    cited: list[str]
    keep: bool = True
    rule: str | None = None


@dataclass
class _Line:
    kind: str  # "heading" | "blank" | "text"
    raw: str = ""
    prefix: str = ""
    claims: list[_Claim] = field(default_factory=list)


@dataclass
class GroundedReport:
    markdown: str
    grounding: ReportGrounding


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _parse(markdown: str) -> list[_Line]:
    lines: list[_Line] = []
    for raw in markdown.replace("\r\n", "\n").split("\n"):
        if not raw.strip():
            lines.append(_Line("blank"))
            continue
        if _HEADING_RE.match(raw):
            lines.append(_Line("heading", raw=_CITE_RE.sub("", raw).rstrip()))
            continue
        bullet = _BULLET_RE.match(raw)
        prefix, body = (bullet.group(1), bullet.group(2)) if bullet else ("", raw.strip())
        claims = [
            _Claim(text=s.strip(), cited=_cited(s))
            for s in _SENTENCE_SPLIT_RE.split(body)
            if s.strip()
        ]
        lines.append(_Line("text", prefix=prefix, claims=claims))
    return lines


def _cited(sentence: str) -> list[str]:
    out: list[str] = []
    for group in _CITE_RE.findall(sentence):
        for ident in group.split(","):
            ident = ident.strip()
            if ident not in out:
                out.append(ident)
    return out


def _plain(sentence: str) -> str:
    """The sentence without its citation markers or Markdown emphasis."""
    return re.sub(r"[*_`]", "", _CITE_RE.sub("", sentence))


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def _supported_numbers(items: Sequence[EvidenceItem]) -> tuple[set[str], list[float]]:
    clocks: set[str] = set()
    values: list[float] = []
    for it in items:
        if it.kind == "judge":  # a judgement can't vouch for a figure
            continue
        clocks.update(_CLOCK_RE.findall(it.label))
        for m in _NUMBER_RE.finditer(_CLOCK_RE.sub(" ", it.label)):
            values.append(float(m.group(1)))
        for v in it.facts.values():
            if isinstance(v, int | float) and not isinstance(v, bool):
                values.append(float(v))
    derived = list(values)
    for v in values:
        derived += [v * 100, v / 60, v * 60]
    return clocks, derived


def _matches(x: float, unit: str | None, supported: list[float]) -> bool:
    for v in supported:
        if abs(x - v) <= max(0.006, 0.005 * abs(v)):
            return True
        if unit and unit.startswith("min") and abs(x - round(v)) < 1e-9 and abs(x - v) < 0.5:
            return True  # "about 3 minutes" for 170 s
        if unit in ("%", "percent") and abs(x - v) < 0.51:
            return True  # rounding of a share
    return False


def _number_problem(sentence: str, items: Sequence[EvidenceItem]) -> bool:
    text = _plain(sentence)
    clocks, supported = _supported_numbers(items)
    for c in _CLOCK_RE.findall(text):
        if c not in clocks:
            return True
    text = _CLOCK_RE.sub(" ", text)
    for m in _NUMBER_RE.finditer(text):
        raw, unit = m.group(1), (m.group(2) or "").lower() or None
        if "." not in raw and unit is None:
            continue  # a bare integer ("two agents", "step 3") is not checked
        if not _matches(float(raw), unit, supported):
            return True
    return False


def loaded_term_rule(text: str) -> str | None:
    """The ``loaded-terms-1`` rule that ``text`` breaks, or None. Shared with other
    interviewer-facing text (the interview guide, ADR-016)."""
    plain = _plain(text)
    for rule, pattern in _FORBIDDEN:
        if pattern.search(plain):
            return rule
    return None


def _apply_rules(claims: list[_Claim], catalogue: dict[str, EvidenceItem]) -> None:
    for c in claims:
        rule = loaded_term_rule(c.text)
        if rule is not None:
            c.keep, c.rule = False, rule
            continue
        if not c.cited:
            c.keep, c.rule = False, "uncited"
        elif any(i not in catalogue for i in c.cited):
            c.keep, c.rule = False, "unknown_evidence"
        elif _number_problem(c.text, [catalogue[i] for i in c.cited]):
            c.keep, c.rule = False, "unsupported_number"


# ---------------------------------------------------------------------------
# Optional second-model review
# ---------------------------------------------------------------------------

REVIEWER_SYSTEM_PROMPT = """\
You check an assessment report against its evidence. For each numbered claim you get the
claim and the evidence items it cites. A claim is supported only if the cited evidence
states or directly implies it; interpretation that goes beyond the evidence (motives,
character, predictions about the person) is not supported.

Reply with JSON only: {"unsupported": [<claim numbers>]}
"""


async def _review(
    claims: list[_Claim], catalogue: dict[str, EvidenceItem], client: LLMClient
) -> str:
    kept = [c for c in claims if c.keep]
    if not kept:
        return "applied"
    payload = [
        {
            "claim": n,
            "text": _plain(c.text).strip(),
            "evidence": [catalogue[i].label for i in c.cited],
        }
        for n, c in enumerate(kept)
    ]
    with llm_purpose("report_review"):
        response = await client.acomplete(
            messages=[
                {"role": "system", "content": REVIEWER_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(payload, indent=1)},
            ],
            model=REVIEWER_MODEL,
            max_tokens=512,
        )
    logger.info(
        "report_review_complete",
        model_version=response.model,
        latency_ms=response.latency_ms,
        token_count=response.total_tokens,
    )
    try:
        raw = response.content.strip()
        raw = raw[raw.index("{") : raw.rindex("}") + 1]
        flagged = {int(n) for n in json.loads(raw).get("unsupported", [])}
    except (ValueError, TypeError, AttributeError):
        logger.warning("report_review_unparseable")
        return "failed"
    for n in flagged:
        if 0 <= n < len(kept):
            kept[n].keep, kept[n].rule = False, "not_entailed"
    return "applied"


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


def _evidence_section(ids: Sequence[str], catalogue: dict[str, EvidenceItem]) -> str:
    lines = ["", "### Evidence", ""]
    for i in ids:
        it = catalogue[i]
        lines.append(f"- [{i}] {it.label}")
    return "\n".join(lines)


def _render(lines: list[_Line]) -> str:
    out: list[str] = []
    for ln in lines:
        if ln.kind == "blank":
            out.append("")
        elif ln.kind == "heading":
            out.append(ln.raw)
        else:
            kept = [c.text for c in ln.claims if c.keep]
            if kept:
                out.append(ln.prefix + " ".join(kept))
    # Drop headings left with nothing under them, then collapse blank runs.
    cleaned: list[str] = []
    for i, line in enumerate(out):
        if _HEADING_RE.match(line):
            nxt = next((x for x in out[i + 1 :] if x.strip()), None)
            if nxt is None or _HEADING_RE.match(nxt):
                continue
        if not line.strip() and (not cleaned or not cleaned[-1].strip()):
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()


def fallback_report(evidence: Sequence[EvidenceItem]) -> tuple[str, list[str]]:
    """A deterministic report from the evidence alone: every sentence is an item label."""
    by_kind: dict[str, list[EvidenceItem]] = {}
    for it in evidence:
        by_kind.setdefault(it.kind, []).append(it)
    sections = [
        ("Scores", ["score"]),
        ("Agent errors and corrections", ["fault", "false_alarms"]),
        ("Under pressure", ["chaos", "first_response"]),
        ("Working habits", ["verification", "phases", "prompts"]),
        ("Incident outcome", ["outcome", "session"]),
    ]
    # The heading says what this is; headings are not claims, so it needs no citation.
    out = ["## Session summary (built from the session evidence)"]
    cited: list[str] = []
    for title, kinds in sections:
        items = [it for k in kinds for it in by_kind.get(k, [])]
        if not items:
            continue
        out += ["", f"### {title}", ""]
        for it in items:
            out.append(f"- {it.label} [{it.id}].")
            cited.append(it.id)
    return "\n".join(out), cited


async def ground_report(
    markdown: str,
    evidence: Sequence[EvidenceItem],
    *,
    reviewer: LLMClient | None = None,
) -> GroundedReport:
    """Remove every sentence the evidence does not support; fall back if too little is left.

    ``reviewer`` runs the optional second-model check; pass None to skip it.
    """
    catalogue = {it.id: it for it in evidence}
    lines = _parse(markdown or "")
    claims = [c for ln in lines if ln.kind == "text" for c in ln.claims]
    _apply_rules(claims, catalogue)

    reviewer_status = "off"
    if reviewer is not None and any(c.keep for c in claims):
        reviewer_status = await _review(claims, catalogue, reviewer)

    kept = [c for c in claims if c.keep]
    removed = [RemovedClaim(rule=c.rule, cited=c.cited) for c in claims if not c.keep]  # type: ignore[arg-type]
    share = len(removed) / len(claims) if claims else 1.0

    if len(kept) >= MIN_KEPT_CLAIMS and share <= MAX_REMOVED_SHARE:
        body = _render(lines)
        ids = _cited(body)
        status = "grounded"
    else:
        body, ids = fallback_report(evidence)
        status = "fallback"

    markdown_out = body + (_evidence_section(ids, catalogue) if ids else "")
    grounding = ReportGrounding(
        version=GROUNDING_VERSION,
        status=status,  # type: ignore[arg-type]
        claims_total=len(claims),
        claims_kept=len(kept) if status == "grounded" else 0,
        removed=removed,
        reviewer=reviewer_status,  # type: ignore[arg-type]
        evidence=[catalogue[i] for i in ids],
    )
    logger.info(
        "report_grounding_complete",
        status=status,
        claims_total=len(claims),
        claims_removed=len(removed),
        rules=sorted({r.rule for r in removed}),
    )
    return GroundedReport(markdown=markdown_out, grounding=grounding)
