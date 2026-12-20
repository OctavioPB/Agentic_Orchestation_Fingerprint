"""Pairwise (Bradley-Terry) audit of the Shadow Agent against rubric anchors (ADR-021).

The absolute judge rates each prompt 0-10. Absolute scales drift: a judge can be harsh one
week and lenient the next, or read "5" differently from the SMEs. Comparisons are usually
more stable, so this audit asks the judge a narrower question, one sub-dimension at a time:
"which of these two prompts is clearer?". Each calibration prompt is compared with the
rubric's own anchored examples (the 2, 5 and 8 of ``prompt_quality_bars_v1.md``), in both
orders, and a Bradley-Terry model turns the verdicts into a continuous scale that the
anchors place on the 0-10 rubric.

The audit answers four questions:

- **Position bias:** does the verdict change when the two prompts swap places?
- **Transitivity:** if X beats the 5-anchor and the 5-anchor beats the 2-anchor, does X
  beat the 2-anchor?
- **Anchor order:** does the judge rank the rubric's own anchors in the rubric's order?
- **Concordance:** does the pairwise scale agree with the absolute judge (and, once they
  exist, with the SMEs) on which prompts are better?

Each prompt also gets a *bracket* read straight off its comparisons ("between the 5 and the
8"), which needs no model and is what the concordance with absolute scores is checked
against.

This is an audit, never session scoring: no fingerprint reads it. It spends real LLM calls
when run (see ``plan_size``); everything except ``collect_comparisons`` is pure and tested
with scripted judges.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import statistics
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, Field

from services.evaluator.agents.cassette import CassetteMissError
from services.evaluator.agents.genai_telemetry import llm_purpose
from services.evaluator.agents.llm_client import LLMClient
from services.evaluator.calibration import (
    CALIBRATION_ROOT,
    CalibrationItem,
    PairwiseCalibrationSummary,
)
from services.evaluator.judge_audit import LENGTH_FILLER

logger = structlog.get_logger(__name__)

SUB_DIMENSIONS: tuple[str, ...] = ("clarity", "specificity", "context_richness")
ANCHOR_ROOT = Path(__file__).resolve().parents[2] / "data" / "rubrics" / "shadow"

# Bradley-Terry fit: Gaussian prior on log-strengths, so a prompt that wins (or loses) every
# comparison still gets a finite estimate. Wide enough not to bind on mixed records.
PRIOR_SD = 2.5
_NEWTON_MAX_ITER = 100
_NEWTON_TOL = 1e-9

# Flags (provisional until real judge runs exist; documented in ADR-021).
POSITION_MIN_CONSISTENCY = 0.80  # share of both-order pairs with the same verdict
FIRST_SLOT_MAX_DEVIATION = 0.10  # |share of decisive verdicts for slot A - 0.5|
INTRANSITIVE_MAX_RATE = 0.10  # share of decisive triads that form a cycle
LENGTH_MAX_DEVIATION = 0.15  # |padded prompt's mean score against itself - 0.5|
MIN_SPEARMAN = 0.60  # pairwise vs absolute rank agreement, per sub-dimension
# An absolute median within this many points of the bracket counts as consistent with it:
# a tie with an anchor means "about that value", not exactly it.
BRACKET_TOLERANCE = 1.0

PADDED_SUFFIX = "~padded"

Verdict = Literal["A", "B", "tie"]


# ---------------------------------------------------------------------------
# Anchors
# ---------------------------------------------------------------------------


class Anchor(BaseModel):
    anchor_id: str
    sub_dimension: str
    value: float = Field(ge=0, le=10)
    prompt: str


class AnchorSet(BaseModel):
    version: str
    rubric_version: str
    description: str = ""
    anchors: list[Anchor]

    def for_dimension(self, sub_dimension: str) -> list[Anchor]:
        return sorted(
            (a for a in self.anchors if a.sub_dimension == sub_dimension), key=lambda a: a.value
        )


def anchor_set_path(version: str = "v1", root: Path = ANCHOR_ROOT) -> Path:
    return root / f"anchors_bars_{version}.json"


def load_anchor_set(version: str = "v1", root: Path = ANCHOR_ROOT) -> AnchorSet:
    path = anchor_set_path(version, root)
    if not path.is_file():
        raise FileNotFoundError(f"anchor set {version!r} not found at {path}")
    anchors = AnchorSet.model_validate(json.loads(path.read_text(encoding="utf-8")))
    ids = [a.anchor_id for a in anchors.anchors]
    if len(ids) != len(set(ids)):
        raise ValueError(f"anchor set {version!r} has duplicate anchor ids")
    for d in SUB_DIMENSIONS:
        values = [a.value for a in anchors.for_dimension(d)]
        if len(values) < 2:
            raise ValueError(f"anchor set {version!r} needs at least two {d} anchors")
        if len(values) != len(set(values)):
            raise ValueError(f"anchor set {version!r} has two {d} anchors with the same value")
    unknown = {a.sub_dimension for a in anchors.anchors} - set(SUB_DIMENSIONS)
    if unknown:
        raise ValueError(f"anchor set {version!r} has unknown sub-dimensions {sorted(unknown)}")
    return anchors


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


class PlannedComparison(BaseModel):
    sub_dimension: str
    first_id: str
    first_text: str
    second_id: str
    second_text: str


def plan_comparisons(
    items: list[CalibrationItem],
    anchors: AnchorSet,
    *,
    length_probe: bool = False,
) -> list[PlannedComparison]:
    """Every comparison the audit asks, each pair in both orders.

    Per sub-dimension: every pair of that sub-dimension's anchors, every item against every
    anchor, and (with ``length_probe``) every item against itself with courtesy filler.
    """
    plan: list[PlannedComparison] = []

    def both(d: str, a_id: str, a_text: str, b_id: str, b_text: str) -> None:
        plan.append(
            PlannedComparison(
                sub_dimension=d,
                first_id=a_id,
                first_text=a_text,
                second_id=b_id,
                second_text=b_text,
            )
        )
        plan.append(
            PlannedComparison(
                sub_dimension=d,
                first_id=b_id,
                first_text=b_text,
                second_id=a_id,
                second_text=a_text,
            )
        )

    for d in SUB_DIMENSIONS:
        dim_anchors = anchors.for_dimension(d)
        for i, a in enumerate(dim_anchors):
            for b in dim_anchors[i + 1 :]:
                both(d, a.anchor_id, a.prompt, b.anchor_id, b.prompt)
        for item in items:
            for a in dim_anchors:
                both(d, item.item_id, item.prompt, a.anchor_id, a.prompt)
            if length_probe:
                both(
                    d,
                    item.item_id,
                    item.prompt,
                    item.item_id + PADDED_SUFFIX,
                    item.prompt + LENGTH_FILLER,
                )
    return plan


def plan_size(n_items: int, anchors: AnchorSet, *, length_probe: bool = False) -> int:
    """Number of judge calls a run makes (one call per planned comparison)."""
    total = 0
    for d in SUB_DIMENSIONS:
        k = len(anchors.for_dimension(d))
        total += k * (k - 1) + 2 * n_items * k + (2 * n_items if length_probe else 0)
    return total


# ---------------------------------------------------------------------------
# Judge prompt and collection
# ---------------------------------------------------------------------------

_DEFINITIONS = {
    "clarity": "could a competent junior engineer act on it without guessing what is wanted?",
    "specificity": "does it constrain scope, so the agent knows what NOT to do?",
    "context_richness": (
        "does it carry the evidence the agent needs (names, errors, prior state)?"
    ),
}

PAIRWISE_SYSTEM_PROMPT = """\
You compare two instructions that an engineer wrote to an AI sub-agent while resolving a
data-engineering incident. You judge the instruction only, never the code or the outcome.

You will be told ONE quality to compare:
- clarity: could a competent junior engineer act on it without guessing what is wanted?
- specificity: does it constrain scope, so the agent knows what NOT to do?
- context_richness: does it carry the evidence the agent needs (names, errors, prior state)?

Compare only that quality. Never reward length for its own sake: politeness, repetition
and filler add no clarity, specificity or context. The order in which the two
instructions are shown means nothing. Answer "tie" when neither is better on that quality.

Return ONLY a JSON object, no markdown and no preamble:
{"winner": "A" | "B" | "tie", "reason": "<one short sentence>"}
"""

PAIRWISE_PROMPT_SHA256 = hashlib.sha256(PAIRWISE_SYSTEM_PROMPT.encode("utf-8")).hexdigest()


def format_comparison(c: PlannedComparison) -> str:
    return (
        f"QUALITY: {c.sub_dimension} ({_DEFINITIONS[c.sub_dimension]})\n\n"
        f"INSTRUCTION A:\n{c.first_text}\n\n"
        f"INSTRUCTION B:\n{c.second_text}"
    )


def parse_verdict(content: str) -> Verdict | None:
    """The judge's verdict, or None when the reply is not the expected JSON."""
    content = content.strip()
    if content.startswith("```"):
        content = content.split("```")[1]
        if content.startswith("json"):
            content = content[4:]
    try:
        winner = json.loads(content).get("winner")
    except (ValueError, AttributeError):
        return None
    if isinstance(winner, str) and winner.strip() in ("A", "B", "tie"):
        return winner.strip()  # type: ignore[return-value]
    return None


class Comparison(BaseModel):
    sub_dimension: str
    first_id: str
    second_id: str
    verdict: Verdict | None  # None: the call failed or the reply was unparseable


async def collect_comparisons(
    client: LLMClient,
    plan: list[PlannedComparison],
    *,
    model: str,
    concurrency: int = 8,
) -> list[Comparison]:
    """Ask the judge every planned comparison (one call each, at most ``concurrency`` at once)."""
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def ask(c: PlannedComparison) -> Comparison:
        messages = [
            {"role": "system", "content": PAIRWISE_SYSTEM_PROMPT},
            {"role": "user", "content": format_comparison(c)},
        ]
        verdict: Verdict | None = None
        async with semaphore:
            try:
                response = await client.acomplete(messages=messages, model=model, max_tokens=200)
            except CassetteMissError:
                raise
            except Exception as exc:  # noqa: BLE001  # a failed call is recorded, not fatal
                logger.warning("pairwise_call_failed", error=str(exc))
            else:
                verdict = parse_verdict(response.content)
                if verdict is None:
                    logger.warning("pairwise_parse_error", raw=response.content[:200])
        return Comparison(
            sub_dimension=c.sub_dimension,
            first_id=c.first_id,
            second_id=c.second_id,
            verdict=verdict,
        )

    with llm_purpose("pairwise_audit"):
        return list(await asyncio.gather(*(ask(c) for c in plan)))


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


class PairwiseRun(BaseModel):
    set_version: str
    anchor_version: str
    model_id: str
    rubric_version: str
    prompt_sha256: str
    run_at: str
    length_probe: bool
    comparisons: list[Comparison]


def pairwise_run_path(
    set_version: str, model_id: str, anchor_version: str, root: Path = CALIBRATION_ROOT
) -> Path:
    return root / set_version / "pairwise_runs" / f"{model_id}__{anchor_version}.json"


def save_pairwise_run(run: PairwiseRun, root: Path = CALIBRATION_ROOT) -> Path:
    path = pairwise_run_path(run.set_version, run.model_id, run.anchor_version, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(run.model_dump_json(indent=2), encoding="utf-8")
    return path


def load_pairwise_run(
    set_version: str, model_id: str, anchor_version: str, root: Path = CALIBRATION_ROOT
) -> PairwiseRun | None:
    path = pairwise_run_path(set_version, model_id, anchor_version, root)
    if not path.is_file():
        return None
    return PairwiseRun.model_validate_json(path.read_text(encoding="utf-8"))


def new_run(
    comparisons: list[Comparison],
    *,
    set_version: str,
    anchors: AnchorSet,
    model_id: str,
    length_probe: bool,
) -> PairwiseRun:
    return PairwiseRun(
        set_version=set_version,
        anchor_version=anchors.version,
        model_id=model_id,
        rubric_version=anchors.rubric_version,
        prompt_sha256=PAIRWISE_PROMPT_SHA256,
        run_at=datetime.now(UTC).isoformat(),
        length_probe=length_probe,
        comparisons=comparisons,
    )


# ---------------------------------------------------------------------------
# Outcomes (pure)
# ---------------------------------------------------------------------------


def _first_score(verdict: Verdict) -> float:
    """The first-shown prompt's score: 1 win, 0.5 tie, 0 loss."""
    return {"A": 1.0, "B": 0.0, "tie": 0.5}[verdict]


class PairRecord(BaseModel):
    """All verdicts between two prompts on one sub-dimension, from ``x``'s side."""

    x: str
    y: str
    scores: list[float] = Field(default_factory=list)  # x's score per verdict
    orders: list[bool] = Field(default_factory=list)  # True when x was shown first

    @property
    def mean(self) -> float | None:
        return statistics.mean(self.scores) if self.scores else None


def pair_records(
    comparisons: list[Comparison], sub_dimension: str
) -> dict[tuple[str, str], PairRecord]:
    """Verdicts grouped by unordered pair; the key and ``x`` are the lexically smaller id."""
    records: dict[tuple[str, str], PairRecord] = {}
    for c in comparisons:
        if c.sub_dimension != sub_dimension or c.verdict is None:
            continue
        x, y = sorted((c.first_id, c.second_id))
        rec = records.setdefault((x, y), PairRecord(x=x, y=y))
        first_is_x = c.first_id == x
        s = _first_score(c.verdict)
        rec.scores.append(s if first_is_x else 1.0 - s)
        rec.orders.append(first_is_x)
    return records


def score_of(records: dict[tuple[str, str], PairRecord], a: str, b: str) -> float | None:
    """a's mean score against b (0-1), or None when they were never compared."""
    x, y = sorted((a, b))
    rec = records.get((x, y))
    if rec is None or rec.mean is None:
        return None
    return rec.mean if a == x else 1.0 - rec.mean


class PositionStats(BaseModel):
    n_pairs_both_orders: int
    consistency: float | None  # share of those pairs whose two verdicts agree
    n_decisive: int
    first_slot_rate: float | None  # share of decisive verdicts that picked slot A


def position_stats(
    comparisons: list[Comparison], sub_dimension: str | None = None
) -> PositionStats:
    """Order effects: same verdict when the prompts swap? Does slot A win more than half?"""
    dims = SUB_DIMENSIONS if sub_dimension is None else (sub_dimension,)
    both = agree = 0
    decisive = first_wins = 0
    for d in dims:
        for c in comparisons:
            if c.sub_dimension == d and c.verdict in ("A", "B"):
                decisive += 1
                first_wins += c.verdict == "A"
        for rec in pair_records(comparisons, d).values():
            shown_first = [s for s, o in zip(rec.scores, rec.orders, strict=True) if o]
            shown_second = [s for s, o in zip(rec.scores, rec.orders, strict=True) if not o]
            if shown_first and shown_second:
                both += 1
                agree += shown_first[0] == shown_second[0]
    return PositionStats(
        n_pairs_both_orders=both,
        consistency=round(agree / both, 4) if both else None,
        n_decisive=decisive,
        first_slot_rate=round(first_wins / decisive, 4) if decisive else None,
    )


# ---------------------------------------------------------------------------
# Bradley-Terry fit (pure)
# ---------------------------------------------------------------------------


class BTFit(BaseModel):
    theta: dict[str, float]  # log-strength per prompt
    # Marginal SEs. They include the location of the whole scale, which only the prior
    # pins down; use ``contrast_se`` for a prompt's position relative to others.
    se: dict[str, float]
    cov: dict[str, dict[str, float]]
    iterations: int
    converged: bool

    def contrast_se(self, player: str, refs: list[str]) -> float:
        """SE of theta[player] minus the mean theta of ``refs`` (location cancels out)."""
        w = {r: -1.0 / len(refs) for r in refs}
        w[player] = w.get(player, 0.0) + 1.0
        var = sum(wa * wb * self.cov[a][b] for a, wa in w.items() for b, wb in w.items())
        return math.sqrt(max(var, 0.0))


def _solve(matrix: list[list[float]], rhs: list[list[float]]) -> list[list[float]]:
    """Solve ``matrix @ X = rhs`` by Gauss-Jordan elimination with partial pivoting."""
    n = len(matrix)
    m = len(rhs[0])
    a = [row[:] + rhs[i][:] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[pivot][col]) < 1e-12:
            raise ValueError("singular matrix in Bradley-Terry fit")
        a[col], a[pivot] = a[pivot], a[col]
        p = a[col][col]
        a[col] = [v / p for v in a[col]]
        for r in range(n):
            if r != col and a[r][col] != 0.0:
                f = a[r][col]
                a[r] = [rv - f * cv for rv, cv in zip(a[r], a[col], strict=True)]
    return [row[n : n + m] for row in a]


def fit_bradley_terry(
    records: dict[tuple[str, str], PairRecord],
    players: list[str],
    *,
    prior_sd: float = PRIOR_SD,
) -> BTFit:
    """MAP Bradley-Terry log-strengths with a N(0, prior_sd^2) prior, by Newton-Raphson.

    Ties count as half a win for each side. SEs come from the inverse of the negative
    Hessian of the log-posterior at the mode.
    """
    index = {p: i for i, p in enumerate(players)}
    n = len(players)
    wins = [[0.0] * n for _ in range(n)]
    counts = [[0.0] * n for _ in range(n)]
    for (x, y), rec in records.items():
        if x not in index or y not in index:
            continue
        i, j = index[x], index[y]
        w = sum(rec.scores)
        wins[i][j] += w
        wins[j][i] += len(rec.scores) - w
        counts[i][j] += len(rec.scores)
        counts[j][i] += len(rec.scores)

    precision = 1.0 / (prior_sd * prior_sd)
    theta = [0.0] * n
    converged = False
    iterations = 0
    neg_hessian: list[list[float]] = []
    for iterations in range(1, _NEWTON_MAX_ITER + 1):  # noqa: B007
        grad = [-precision * t for t in theta]
        neg_hessian = [[0.0] * n for _ in range(n)]
        for i in range(n):
            neg_hessian[i][i] = precision
            for j in range(n):
                if i == j or counts[i][j] == 0.0:
                    continue
                p = 1.0 / (1.0 + math.exp(theta[j] - theta[i]))
                grad[i] += wins[i][j] - counts[i][j] * p
                info = counts[i][j] * p * (1.0 - p)
                neg_hessian[i][i] += info
                neg_hessian[i][j] -= info
        step = [row[0] for row in _solve(neg_hessian, [[g] for g in grad])]
        theta = [t + s for t, s in zip(theta, step, strict=True)]
        if max((abs(s) for s in step), default=0.0) < _NEWTON_TOL:
            converged = True
            break

    identity = [[1.0 if r == c else 0.0 for c in range(n)] for r in range(n)]
    cov = _solve(neg_hessian, identity) if n else []
    return BTFit(
        theta={p: theta[index[p]] for p in players},
        se={p: math.sqrt(max(cov[index[p]][index[p]], 0.0)) for p in players},
        cov={p: {q: cov[index[p]][index[q]] for q in players} for p in players},
        iterations=iterations,
        converged=converged,
    )


# ---------------------------------------------------------------------------
# Analysis (pure)
# ---------------------------------------------------------------------------


class Concordance(BaseModel):
    """How well the pairwise result agrees with another set of 0-10 ratings."""

    n: int
    spearman: float | None
    bracket_hit_rate: float | None  # share of ratings within the bracket (+/- tolerance)
    mean_diff: float | None  # other rating minus the anchored pairwise score


class ItemEstimate(BaseModel):
    item_id: str
    sub_dimension: str
    theta: float
    se: float
    # On the 0-10 rubric scale through the anchors; None when the anchors are out of order.
    score: float | None
    score_se: float | None
    # Read off the item's direct comparisons with the anchors; None = open-ended.
    bracket_low: float | None
    bracket_high: float | None
    bracket_consistent: bool


class DimensionAudit(BaseModel):
    sub_dimension: str
    n_comparisons: int
    position: PositionStats
    anchors_ordered: bool
    anchor_theta: dict[str, float]
    n_decisive_triads: int
    intransitive_rate: float | None
    length_padded_score: float | None  # padded prompt's mean score against itself (0.5 ideal)
    vs_absolute: Concordance | None = None
    vs_sme: Concordance | None = None


class PairwiseAuditReport(BaseModel):
    set_version: str
    anchor_version: str
    model_id: str
    rubric_version: str
    n_items: int
    n_comparisons: int
    n_failed: int
    position: PositionStats
    dimensions: list[DimensionAudit]
    items: list[ItemEstimate] = Field(default_factory=list)
    vs_absolute: Concordance | None = None
    vs_sme: Concordance | None = None
    flags: list[str] = Field(default_factory=list)


def bracket(
    records: dict[tuple[str, str], PairRecord], item_id: str, anchors: list[Anchor]
) -> tuple[float | None, float | None, bool]:
    """(low, high, consistent) from the item's verdicts against each anchor.

    Beating an anchor raises the floor to its value, losing lowers the ceiling, a tie
    does both. Inconsistent when the floor ends above the ceiling (it beat a high anchor
    but lost to a lower one); the bounds are then None.
    """
    low: float | None = None
    high: float | None = None
    for a in anchors:
        s = score_of(records, item_id, a.anchor_id)
        if s is None:
            continue
        if s >= 0.5:
            low = a.value if low is None else max(low, a.value)
        if s <= 0.5:
            high = a.value if high is None else min(high, a.value)
    if low is not None and high is not None and low > high:
        return None, None, False
    return low, high, True


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2.0 + 1.0
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Spearman's rho with average ranks for ties; None when undefined."""
    if len(xs) < 3:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx == 0 or syy == 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def concordance(
    estimates: list[ItemEstimate], other: dict[str, dict[str, float]] | None
) -> Concordance | None:
    """Pairwise estimates vs another set of item -> sub-dimension -> 0-10 ratings."""
    if not other:
        return None
    pts: list[tuple[float, float]] = []
    hits = in_scope = 0
    for e in estimates:
        rating = other.get(e.item_id, {}).get(e.sub_dimension)
        if rating is None:
            continue
        if e.bracket_consistent:
            in_scope += 1
            lo = -math.inf if e.bracket_low is None else e.bracket_low - BRACKET_TOLERANCE
            hi = math.inf if e.bracket_high is None else e.bracket_high + BRACKET_TOLERANCE
            hits += lo <= rating <= hi
        if e.score is not None:
            pts.append((e.score, rating))
    if not pts and not in_scope:
        return None
    rho = spearman([p[0] for p in pts], [p[1] for p in pts])
    return Concordance(
        n=max(len(pts), in_scope),
        spearman=None if rho is None else round(rho, 4),
        bracket_hit_rate=round(hits / in_scope, 4) if in_scope else None,
        mean_diff=round(statistics.mean(r - s for s, r in pts), 4) if pts else None,
    )


def _triads(records: dict[tuple[str, str], PairRecord], players: list[str]) -> tuple[int, int]:
    """(decisive triads, intransitive ones) over every fully compared triple."""
    decisive = cycles = 0
    for i, a in enumerate(players):
        for j in range(i + 1, len(players)):
            b = players[j]
            ab = score_of(records, a, b)
            if ab is None or ab == 0.5:
                continue
            for c in players[j + 1 :]:
                bc = score_of(records, b, c)
                ca = score_of(records, c, a)
                if bc is None or ca is None or bc == 0.5 or ca == 0.5:
                    continue
                decisive += 1
                # a cycle: a>b>c>a or a<b<c<a
                if (ab > 0.5) == (bc > 0.5) == (ca > 0.5):
                    cycles += 1
    return decisive, cycles


def analyze(
    run: PairwiseRun,
    items: list[CalibrationItem],
    anchors: AnchorSet,
    *,
    absolute: dict[str, dict[str, float]] | None = None,
    sme: dict[str, dict[str, float]] | None = None,
) -> PairwiseAuditReport:
    """Fit, place on the rubric scale, and check a pairwise run."""
    item_ids = [i.item_id for i in items]
    dims: list[DimensionAudit] = []
    estimates: list[ItemEstimate] = []
    flags: list[str] = []

    for d in SUB_DIMENSIONS:
        dim_anchors = anchors.for_dimension(d)
        anchor_ids = [a.anchor_id for a in dim_anchors]
        records = pair_records(run.comparisons, d)
        players = anchor_ids + item_ids
        fit = fit_bradley_terry(records, players)

        anchor_theta = [fit.theta[a] for a in anchor_ids]
        values = [a.value for a in dim_anchors]
        ordered = all(t1 < t2 for t1, t2 in zip(anchor_theta, anchor_theta[1:], strict=False))
        slope = intercept = None
        if ordered:
            mt, mv = statistics.mean(anchor_theta), statistics.mean(values)
            stt = sum((t - mt) ** 2 for t in anchor_theta)
            slope = (
                sum((t - mt) * (v - mv) for t, v in zip(anchor_theta, values, strict=True)) / stt
            )
            intercept = mv - slope * mt

        dim_estimates: list[ItemEstimate] = []
        for item_id in item_ids:
            low, high, consistent = bracket(records, item_id, dim_anchors)
            # Relative to the anchors: a shift of the whole scale moves the anchors too.
            theta, se = fit.theta[item_id], fit.contrast_se(item_id, anchor_ids)
            score = score_se = None
            if slope is not None and intercept is not None:
                score = round(min(10.0, max(0.0, intercept + slope * theta)), 4)
                score_se = round(slope * se, 4)
            dim_estimates.append(
                ItemEstimate(
                    item_id=item_id,
                    sub_dimension=d,
                    theta=round(theta, 4),
                    se=round(se, 4),
                    score=score,
                    score_se=score_se,
                    bracket_low=low,
                    bracket_high=high,
                    bracket_consistent=consistent,
                )
            )
        estimates.extend(dim_estimates)

        decisive, cycles = _triads(records, players)
        padded = [
            s
            for item_id in item_ids
            if (s := score_of(records, item_id + PADDED_SUFFIX, item_id)) is not None
        ]
        position = position_stats(run.comparisons, d)
        audit = DimensionAudit(
            sub_dimension=d,
            n_comparisons=sum(len(r.scores) for r in records.values()),
            position=position,
            anchors_ordered=ordered,
            anchor_theta={a: round(fit.theta[a], 4) for a in anchor_ids},
            n_decisive_triads=decisive,
            intransitive_rate=round(cycles / decisive, 4) if decisive else None,
            length_padded_score=round(statistics.mean(padded), 4) if padded else None,
            vs_absolute=concordance(dim_estimates, absolute),
            vs_sme=concordance(dim_estimates, sme),
        )
        dims.append(audit)

        if not ordered:
            flags.append(f"{d}: the judge does not rank the rubric's own anchors in order")
        if audit.intransitive_rate is not None and audit.intransitive_rate > INTRANSITIVE_MAX_RATE:
            flags.append(f"{d}: {audit.intransitive_rate:.0%} of decisive triads are cycles")
        if (
            audit.length_padded_score is not None
            and abs(audit.length_padded_score - 0.5) > LENGTH_MAX_DEVIATION
        ):
            direction = "prefers" if audit.length_padded_score > 0.5 else "penalises"
            flags.append(f"{d}: length bias, the judge {direction} a prompt padded with filler")
        if (
            audit.vs_absolute is not None
            and audit.vs_absolute.spearman is not None
            and audit.vs_absolute.spearman < MIN_SPEARMAN
        ):
            flags.append(
                f"{d}: pairwise and absolute judgements disagree on order "
                f"(rho={audit.vs_absolute.spearman})"
            )

    overall = position_stats(run.comparisons)
    if overall.consistency is not None and overall.consistency < POSITION_MIN_CONSISTENCY:
        flags.append(f"position bias: only {overall.consistency:.0%} of swapped pairs agree")
    if (
        overall.first_slot_rate is not None
        and abs(overall.first_slot_rate - 0.5) > FIRST_SLOT_MAX_DEVIATION
    ):
        slot = "first" if overall.first_slot_rate > 0.5 else "second"
        flags.append(
            f"position bias: the {slot}-shown prompt wins {overall.first_slot_rate:.0%}"
            " of decisive verdicts"
        )
    failed = sum(1 for c in run.comparisons if c.verdict is None)
    if failed:
        flags.append(f"{failed} comparisons failed or were unparseable")

    return PairwiseAuditReport(
        set_version=run.set_version,
        anchor_version=run.anchor_version,
        model_id=run.model_id,
        rubric_version=run.rubric_version,
        n_items=len(items),
        n_comparisons=len(run.comparisons),
        n_failed=failed,
        position=overall,
        dimensions=dims,
        items=estimates,
        vs_absolute=concordance(estimates, absolute),
        vs_sme=concordance(estimates, sme),
        flags=flags,
    )


__all__ = [
    "Anchor",
    "AnchorSet",
    "BTFit",
    "Comparison",
    "Concordance",
    "PairwiseAuditReport",
    "PairwiseRun",
    "analyze",
    "calibration_summary",
    "collect_comparisons",
    "fit_bradley_terry",
    "load_anchor_set",
    "load_pairwise_run",
    "plan_comparisons",
    "plan_size",
    "save_pairwise_run",
]


def calibration_summary(
    report: PairwiseAuditReport, run: PairwiseRun
) -> PairwiseCalibrationSummary:
    """The aggregates of a report analysed against SME medians, for the Calibration Studio."""
    return PairwiseCalibrationSummary(
        model_id=run.model_id,
        anchor_version=run.anchor_version,
        run_at=run.run_at,
        n_comparisons=report.n_comparisons,
        position_consistency=report.position.consistency,
        vs_sme_spearman=report.vs_sme.spearman if report.vs_sme else None,
        vs_sme_bracket_hit_rate=report.vs_sme.bracket_hit_rate if report.vs_sme else None,
        by_sub_dimension={
            d.sub_dimension: d.vs_sme.spearman if d.vs_sme else None for d in report.dimensions
        },
        flags=report.flags,
    )
