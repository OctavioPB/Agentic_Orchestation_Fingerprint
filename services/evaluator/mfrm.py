"""Many-facet Rasch measurement (MFRM) for orchid scores (Sprint 16, ADR-012).

Puts every candidate on one logit scale, whichever scenario they took and whichever Shadow
Agent model judged them:

    log P(X = k) / P(X = k-1) = θ_person − δ_scenario − β_dimension − ρ_rater − τ_k

* **Data.** One observation per (candidate, scenario, dimension): the dimension score in
  [0, 1] cut into ``CATEGORY_CUTPOINTS`` categories (rating-scale model, thresholds τ shared
  across dimensions). Only scored dimensions are used; ``insufficient_evidence`` is missing
  data, never a low score. Each candidate's latest fingerprint per scenario is used.
* **Raters.** ``decomposition_score`` is judged by the Shadow Agent, so its rater is the
  model id + rubric version; the other dimensions are deterministic and their rater is the
  scoring version. Rater severities are centred within each dimension, so they measure
  *drift between raters of the same dimension* (e.g. a Shadow model upgrade).
* **Estimation.** Marginal maximum likelihood with EM over a quadrature grid, θ ~ N(0, σ²).
  JMLE is biased with ≤ 6 observations per person; MML is not.
* **Equating.** Scenario difficulties δ are on the same scale only if the design links them:
  ``common_persons`` (candidates who took several scenarios) or, failing that, the weaker
  ``equivalent_groups`` assumption (each scenario's candidates come from the same
  population). The report says which one holds.
* **Sample size.** ``calibrated`` needs ≥ ``MIN_PERSONS_CALIBRATED`` candidates per scenario;
  ≥ ``MIN_PERSONS_EXPLORATORY`` overall is ``exploratory``; fewer is not fitted.

Pure Python (no numpy), like ``fairness.py``. Never changes a score: measures are reported
alongside the fingerprint, not inside it (SCORING_VERSION is unchanged).

**Attribution (Sprint 19, ADR-015, ``shapley-1``).** A session's θ is explained by exact
Shapley values over its dimensions: the value of a set S of dimensions is the EAP θ using
only S's observations, and the empty set is the prior mean (0). The contributions add up
to θ, are equal for dimensions that carry the same information, and a higher category on
one dimension never lowers that dimension's contribution. They depend on the calibration:
a high score on a dimension most candidates score high on contributes little.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

MFRM_VERSION = "mfrm-1"
ATTRIBUTION_VERSION = "shapley-1"
_MAX_SHAPLEY_PLAYERS = 12  # 2^12 EAP evaluations; sessions have at most 6 dimensions
CATEGORY_CUTPOINTS: tuple[float, ...] = (0.25, 0.5, 0.75)  # → categories 0..3
MIN_PERSONS_CALIBRATED = 200
MIN_PERSONS_EXPLORATORY = 50
MIN_LINKING_PERSONS = 30
JUDGED_DIMENSIONS = frozenset({"decomposition_score"})
DIMENSIONS = (
    "efficiency_ratio",
    "trust_calibration",
    "correction_velocity",
    "decomposition_score",
    "chaos_resilience",
    "verification",
)

_QUAD_N = 21
_QUAD_HALF_WIDTH = 5.0
_MAX_STEP = 1.0
_MISFIT_LOW, _MISFIT_HIGH = 0.5, 1.5

Status = Literal["calibrated", "exploratory", "insufficient_data"]
LinkingDesign = Literal["single_scenario", "common_persons", "equivalent_groups", "none"]


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


class Observation(BaseModel):
    person: str
    scenario: str
    item: str
    rater: str
    category: int


def categorize(score: float, cutpoints: Sequence[float] = CATEGORY_CUTPOINTS) -> int:
    return sum(score >= c for c in cutpoints)


def rater_for(item: str, fingerprint: dict[str, Any]) -> str:
    prov = fingerprint.get("provenance") or {}
    if item in JUDGED_DIMENSIONS:
        return f"{prov.get('shadow_model_id', 'unknown')}|{prov.get('shadow_rubric_version')}"
    return f"rules|{prov.get('scoring_version', 'unknown')}"


def observations_from_fingerprint(
    person: str, scenario: str, fingerprint: dict[str, Any]
) -> list[Observation]:
    scores = fingerprint.get("scores") or {}
    details = fingerprint.get("score_details") or {}
    out: list[Observation] = []
    for item in DIMENSIONS:
        value = scores.get(item)
        if value is None:
            continue
        if (details.get(item) or {}).get("status") == "insufficient_evidence":
            continue
        out.append(
            Observation(
                person=person,
                scenario=scenario,
                item=item,
                rater=rater_for(item, fingerprint),
                category=categorize(float(value)),
            )
        )
    return out


# ---------------------------------------------------------------------------
# Report models
# ---------------------------------------------------------------------------


class FacetElement(BaseModel):
    """One scenario, dimension or rater: measure in logits (higher = harder / more severe)."""

    element: str
    measure: float
    se: float | None
    n_obs: int
    infit: float | None = None
    outfit: float | None = None
    misfit: bool = False


class PersonMeasure(BaseModel):
    person: str
    theta: float  # EAP, logits
    psd: float  # posterior SD
    n_obs: int


class MfrmCalibration(BaseModel):
    version: str = MFRM_VERSION
    tenant_id: str = ""
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    status: Status
    reason: str | None = None
    n_persons: int
    n_obs: int
    persons_per_scenario: dict[str, int] = Field(default_factory=dict)
    linking_design: LinkingDesign = "none"
    linking_persons: int = 0
    scenario_components: list[list[str]] = Field(default_factory=list)
    # Observed category → model category (empty categories are collapsed).
    category_map: dict[int, int] = Field(default_factory=dict)
    thresholds: list[float] = Field(default_factory=list)
    sigma: float | None = None
    scenarios: list[FacetElement] = Field(default_factory=list)
    items: list[FacetElement] = Field(default_factory=list)
    raters: list[FacetElement] = Field(default_factory=list)  # element = "item@rater"
    person_reliability: float | None = None
    converged: bool = False
    iterations: int = 0
    log_likelihood: float | None = None

    def offset(self, scenario: str, item: str, rater: str) -> tuple[float, list[str]]:
        """δ + β + ρ for one observation, and the facets that are not calibrated."""
        missing: list[str] = []
        s = {e.element: e.measure for e in self.scenarios}
        i = {e.element: e.measure for e in self.items}
        r = {e.element: e.measure for e in self.raters}
        if scenario not in s:
            missing.append(f"scenario:{scenario}")
        if item not in i:
            missing.append(f"item:{item}")
        key = f"{item}@{rater}"
        if key not in r:
            missing.append(f"rater:{key}")
        return s.get(scenario, 0.0) + i.get(item, 0.0) + r.get(key, 0.0), missing


class Contribution(BaseModel):
    """One dimension's share of a session's θ (exact Shapley value, in logits)."""

    dimension: str
    category: int  # observed score band (0..3, see CATEGORY_CUTPOINTS)
    logits: float


class SessionMeasure(BaseModel):
    """A session on the calibrated scale. Reported next to the scores, never instead."""

    status: Literal["measured", "insufficient_evidence", "not_calibrated"]
    reason: str | None = None
    version: str = MFRM_VERSION
    calibration_status: Status | None = None
    theta: float | None = None
    psd: float | None = None
    # Share of the calibration population below this θ, under θ ~ N(0, σ²).
    percentile: float | None = None
    n_obs: int = 0
    uncalibrated_facets: list[str] = Field(default_factory=list)
    # How θ splits across the dimensions (sums to θ, up to rounding). Empty unless measured.
    attribution_version: str | None = None
    contributions: list[Contribution] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Rating-scale probabilities
# ---------------------------------------------------------------------------


def category_probs(eta: float, thresholds: Sequence[float]) -> list[float]:
    """P(X = k), k = 0..len(thresholds), for logit location η."""
    logits = [0.0]
    acc = 0.0
    for tau in thresholds:
        acc += eta - tau
        logits.append(acc)
    m = max(logits)
    ex = [math.exp(v - m) for v in logits]
    z = sum(ex)
    return [v / z for v in ex]


def _moments(probs: Sequence[float]) -> tuple[float, float]:
    mean = sum(k * p for k, p in enumerate(probs))
    var = sum(k * k * p for k, p in enumerate(probs)) - mean * mean
    return mean, max(var, 1e-12)


def _quadrature() -> tuple[list[float], list[float]]:
    step = 2 * _QUAD_HALF_WIDTH / (_QUAD_N - 1)
    nodes = [-_QUAD_HALF_WIDTH + q * step for q in range(_QUAD_N)]
    w = [math.exp(-0.5 * x * x) for x in nodes]
    z = sum(w)
    return nodes, [v / z for v in w]


def _clamp(x: float) -> float:
    return max(-_MAX_STEP, min(_MAX_STEP, x))


def _phi(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2))


# ---------------------------------------------------------------------------
# Design checks
# ---------------------------------------------------------------------------


def linking(obs: Iterable[Observation]) -> tuple[LinkingDesign, int, list[list[str]]]:
    """How scenarios are linked: by candidates who took several of them, or not at all."""
    by_person: dict[str, set[str]] = defaultdict(set)
    scenarios: set[str] = set()
    for o in obs:
        by_person[o.person].add(o.scenario)
        scenarios.add(o.scenario)
    if not scenarios:
        return "none", 0, []
    parent = {s: s for s in scenarios}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    linkers = 0
    for sc in by_person.values():
        if len(sc) > 1:
            linkers += 1
            first, *rest = sorted(sc)
            for other in rest:
                parent[find(other)] = find(first)
    groups: dict[str, list[str]] = defaultdict(list)
    for s in scenarios:
        groups[find(s)].append(s)
    components = sorted(sorted(g) for g in groups.values())
    if len(scenarios) == 1:
        return "single_scenario", linkers, components
    if len(components) == 1 and linkers >= MIN_LINKING_PERSONS:
        return "common_persons", linkers, components
    return "equivalent_groups", linkers, components


def _collapse_categories(obs: list[Observation]) -> dict[int, int]:
    present = sorted({o.category for o in obs})
    return {c: i for i, c in enumerate(present)}


# ---------------------------------------------------------------------------
# Estimation (MML-EM)
# ---------------------------------------------------------------------------


class _Fit:
    def __init__(self, obs: list[Observation], n_cat: int) -> None:
        self.obs = obs
        self.n_cat = n_cat
        self.persons = sorted({o.person for o in obs})
        self.by_person: dict[str, list[int]] = defaultdict(list)
        for idx, o in enumerate(obs):
            self.by_person[o.person].append(idx)
        self.delta = {s: 0.0 for s in sorted({o.scenario for o in obs})}
        self.beta = {i: 0.0 for i in sorted({o.item for o in obs})}
        self.rho = {f"{o.item}@{o.rater}": 0.0 for o in obs}
        self.tau = [0.0] * (n_cat - 1)
        self.sigma = 1.0
        self.nodes, self.prior = _quadrature()
        self.post: dict[str, list[float]] = {}
        self.loglik = float("-inf")

    def offset(self, o: Observation) -> float:
        return self.delta[o.scenario] + self.beta[o.item] + self.rho[f"{o.item}@{o.rater}"]

    def thetas(self) -> list[float]:
        return [self.sigma * x for x in self.nodes]

    def table(self) -> dict[float, list[list[float]]]:
        """Category probabilities per node for every distinct offset (a few dozen at most)."""
        thetas = self.thetas()
        out: dict[float, list[list[float]]] = {}
        for o in self.obs:
            off = self.offset(o)
            if off not in out:
                out[off] = [category_probs(th - off, self.tau) for th in thetas]
        return out

    def e_step(self) -> None:
        tab = self.table()
        logtab = {k: [[math.log(max(v, 1e-300)) for v in row] for row in rows]
                  for k, rows in tab.items()}
        total = 0.0
        for p in self.persons:
            logl = [math.log(w) for w in self.prior]
            for idx in self.by_person[p]:
                o = self.obs[idx]
                rows = logtab[self.offset(o)]
                for q in range(len(logl)):
                    logl[q] += rows[q][o.category]
            m = max(logl)
            ex = [math.exp(v - m) for v in logl]
            z = sum(ex)
            self.post[p] = [v / z for v in ex]
            total += m + math.log(z)
        self.loglik = total

    def _facet_step(self, tag: str) -> float:
        """One Newton step for one facet at the current parameters (Gauss-Seidel)."""
        tab = {k: [_moments(r) for r in rows] for k, rows in self.table().items()}
        table = {"d": self.delta, "b": self.beta, "r": self.rho}[tag]
        num: dict[str, float] = defaultdict(float)
        den: dict[str, float] = defaultdict(float)
        for o in self.obs:
            key = {"d": o.scenario, "b": o.item, "r": f"{o.item}@{o.rater}"}[tag]
            w = self.post[o.person]
            mom = tab[self.offset(o)]
            for q, wq in enumerate(w):
                if wq < 1e-10:
                    continue
                mean, var = mom[q]
                num[key] += wq * (o.category - mean)
                den[key] += wq * var
        change = 0.0
        for k in table:
            if den[k] > 1e-9:
                # d logL / dδ = −Σ(x − E), d² = −Σ Var: a positive residual makes it easier.
                step = _clamp(num[k] / den[k])
                table[k] -= step
                change = max(change, abs(step))
        return change

    def _threshold_step(self) -> float:
        tab = self.table()
        tnum = [0.0] * len(self.tau)
        tden = [0.0] * len(self.tau)
        for o in self.obs:
            w = self.post[o.person]
            rows = tab[self.offset(o)]
            for q, wq in enumerate(w):
                if wq < 1e-10:
                    continue
                probs = rows[q]
                tail = 0.0
                for j in range(len(self.tau), 0, -1):  # tail = P(X ≥ j)
                    tail += probs[j]
                    tnum[j - 1] += wq * (tail - (1.0 if o.category >= j else 0.0))
                    tden[j - 1] += wq * tail * (1 - tail)
        change = 0.0
        for j in range(len(self.tau)):
            if tden[j] > 1e-9:
                step = _clamp(tnum[j] / tden[j])
                self.tau[j] += step
                change = max(change, abs(step))
        return change

    def m_step(self) -> float:
        change = max(
            self._facet_step("d"),
            self._facet_step("b"),
            self._facet_step("r") if len(self.rho) > len(self.beta) else 0.0,
            self._threshold_step(),
        )
        # Population SD: posterior second moment of θ.
        thetas = self.thetas()
        second = sum(
            sum(w * th * th for w, th in zip(self.post[p], thetas, strict=True))
            for p in self.persons
        ) / len(self.persons)
        new_sigma = min(max(math.sqrt(max(second, 1e-6)), 0.05), 10.0)
        change = max(change, abs(new_sigma - self.sigma))
        self.sigma = new_sigma
        self._identify()
        return change

    def _identify(self) -> None:
        # Raters centred within their dimension (shift absorbed by the dimension).
        by_item: dict[str, list[str]] = defaultdict(list)
        for key in self.rho:
            by_item[key.split("@", 1)[0]].append(key)
        for item, keys in by_item.items():
            m = sum(self.rho[k] for k in keys) / len(keys)
            for k in keys:
                self.rho[k] -= m
            self.beta[item] += m
        # Dimensions centred (shift absorbed by every scenario).
        m = sum(self.beta.values()) / len(self.beta)
        for k in self.beta:
            self.beta[k] -= m
        for k in self.delta:
            self.delta[k] += m
        # Thresholds centred.
        if self.tau:
            m = sum(self.tau) / len(self.tau)
            self.tau = [t - m for t in self.tau]
            for k in self.delta:
                self.delta[k] += m


def _fit(obs: list[Observation], n_cat: int, max_iter: int, tol: float) -> tuple[_Fit, bool, int]:
    fit = _Fit(obs, n_cat)
    converged = False
    it = 0
    for it in range(1, max_iter + 1):  # noqa: B007 — reported
        fit.e_step()
        if fit.m_step() < tol:
            converged = True
            break
    fit.e_step()
    return fit, converged, it


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _element_stats(
    fit: _Fit, eap: dict[str, float]
) -> dict[tuple[str, str], tuple[float, float, float, int]]:
    """(info, Σ(x−E)², Σ z², n) per facet element, at each person's EAP θ."""
    acc: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    for o in fit.obs:
        probs = category_probs(eap[o.person] - fit.offset(o), fit.tau)
        mean, var = _moments(probs)
        resid = o.category - mean
        for key in (("d", o.scenario), ("b", o.item), ("r", f"{o.item}@{o.rater}")):
            a = acc[key]
            a[0] += var
            a[1] += resid * resid
            a[2] += resid * resid / var
            a[3] += 1
    return {k: (v[0], v[1], v[2], int(v[3])) for k, v in acc.items()}


def calibrate(
    observations: Iterable[Observation],
    *,
    tenant_id: str = "",
    max_iter: int = 300,
    tol: float = 1e-3,
) -> MfrmCalibration:
    obs = list(observations)
    persons_per_scenario: dict[str, set[str]] = defaultdict(set)
    for o in obs:
        persons_per_scenario[o.scenario].add(o.person)
    counts = {s: len(p) for s, p in sorted(persons_per_scenario.items())}
    n_persons = len({o.person for o in obs})
    design, linkers, components = linking(obs)
    base: dict[str, Any] = {
        "tenant_id": tenant_id,
        "n_persons": n_persons,
        "n_obs": len(obs),
        "persons_per_scenario": counts,
        "linking_design": design,
        "linking_persons": linkers,
        "scenario_components": components,
    }
    if n_persons < MIN_PERSONS_EXPLORATORY:
        return MfrmCalibration(
            status="insufficient_data",
            reason=f"{n_persons} candidates; at least {MIN_PERSONS_EXPLORATORY} are needed",
            **base,
        )
    cmap = _collapse_categories(obs)
    if len(cmap) < 2:
        return MfrmCalibration(
            status="insufficient_data", reason="every observation is in one category", **base
        )
    remapped = [o.model_copy(update={"category": cmap[o.category]}) for o in obs]
    fit, converged, iterations = _fit(remapped, len(cmap), max_iter, tol)

    thetas = fit.thetas()
    eap: dict[str, float] = {}
    psd: dict[str, float] = {}
    for p in fit.persons:
        w = fit.post[p]
        mu = sum(a * b for a, b in zip(w, thetas, strict=True))
        eap[p] = mu
        psd[p] = math.sqrt(max(sum(a * (b - mu) ** 2 for a, b in zip(w, thetas, strict=True)),
                               0.0))
    stats = _element_stats(fit, eap)

    def element(tag: str, name: str, measure: float) -> FacetElement:
        info, sq, z2, n = stats.get((tag, name), (0.0, 0.0, 0.0, 0))
        infit = sq / info if info > 0 else None
        outfit = z2 / n if n else None
        misfit = any(v is not None and not (_MISFIT_LOW <= v <= _MISFIT_HIGH)
                     for v in (infit, outfit))
        return FacetElement(
            element=name,
            measure=round(measure, 4),
            se=round(1 / math.sqrt(info), 4) if info > 0 else None,
            n_obs=n,
            infit=round(infit, 3) if infit is not None else None,
            outfit=round(outfit, 3) if outfit is not None else None,
            misfit=misfit,
        )

    eaps = list(eap.values())
    mean_eap = sum(eaps) / len(eaps)
    var_eap = sum((v - mean_eap) ** 2 for v in eaps) / len(eaps)
    mean_err = sum(v * v for v in psd.values()) / len(psd)
    reliability = var_eap / (var_eap + mean_err) if var_eap + mean_err > 0 else None

    calibrated = all(n >= MIN_PERSONS_CALIBRATED for n in counts.values())
    return MfrmCalibration(
        status="calibrated" if calibrated else "exploratory",
        reason=None if calibrated else (
            f"fewer than {MIN_PERSONS_CALIBRATED} candidates in at least one scenario; "
            "measures are exploratory"
        ),
        category_map=cmap,
        thresholds=[round(t, 4) for t in fit.tau],
        sigma=round(fit.sigma, 4),
        scenarios=[element("d", k, v) for k, v in fit.delta.items()],
        items=[element("b", k, v) for k, v in fit.beta.items()],
        raters=[element("r", k, v) for k, v in sorted(fit.rho.items())],
        person_reliability=round(reliability, 4) if reliability is not None else None,
        converged=converged,
        iterations=iterations,
        log_likelihood=round(fit.loglik, 3),
        **base,
    )


def person_measures(
    observations: Iterable[Observation], calibration: MfrmCalibration
) -> list[PersonMeasure]:
    by_person: dict[str, list[Observation]] = defaultdict(list)
    for o in observations:
        by_person[o.person].append(o)
    out = []
    for person, obs in sorted(by_person.items()):
        # Bulk measurement needs θ only; attribution costs 2^n EAPs per person.
        m = measure_observations(obs, calibration, attribute=False)
        if m.theta is not None and m.psd is not None:
            out.append(PersonMeasure(person=person, theta=m.theta, psd=m.psd, n_obs=m.n_obs))
    return out


def _eap(usable: Sequence[tuple[float, int]], calibration: MfrmCalibration
         ) -> tuple[float, float]:
    """EAP θ and posterior SD given (offset, category) observations; prior N(0, σ²)."""
    nodes, prior = _quadrature()
    sigma = calibration.sigma or 1.0
    logl = [math.log(w) for w in prior]
    for q, x in enumerate(nodes):
        for off, cat in usable:
            logl[q] += math.log(max(category_probs(sigma * x - off, calibration.thresholds)[cat],
                                    1e-300))
    m = max(logl)
    ex = [math.exp(v - m) for v in logl]
    z = sum(ex)
    w = [v / z for v in ex]
    theta = sum(a * sigma * x for a, x in zip(w, nodes, strict=True))
    psd = math.sqrt(sum(a * (sigma * x - theta) ** 2 for a, x in zip(w, nodes, strict=True)))
    return theta, psd


def shapley_contributions(
    players: Sequence[tuple[str, float, int]],
    calibration: MfrmCalibration,
    observed: Sequence[int] | None = None,
) -> list[Contribution]:
    """Exact Shapley values of θ over (dimension, offset, model category) observations.

    ``observed`` gives the score band to report per player (defaults to the model
    category; they differ only when calibration collapsed empty categories).

    v(S) = EAP θ from S's observations alone; v(∅) is the prior mean. Exact enumeration of
    all 2^n coalitions, so the efficiency property holds to floating-point precision.
    """
    n = len(players)
    if n == 0:
        return []
    if n > _MAX_SHAPLEY_PLAYERS:
        raise ValueError(f"{n} observations: too many for exact Shapley values")
    value = [
        _eap([(players[i][1], players[i][2]) for i in range(n) if mask >> i & 1],
             calibration)[0]
        for mask in range(1 << n)
    ]
    fact = [math.factorial(k) for k in range(n + 1)]
    phi = [0.0] * n
    for i in range(n):
        bit = 1 << i
        for mask in range(1 << n):
            if mask & bit:
                continue
            size = bin(mask).count("1")
            weight = fact[size] * fact[n - size - 1] / fact[n]
            phi[i] += weight * (value[mask | bit] - value[mask])
    bands = list(observed) if observed is not None else [c for _, _, c in players]
    return [
        Contribution(dimension=d, category=band, logits=round(p, 4))
        for (d, _, _), band, p in zip(players, bands, phi, strict=True)
    ]


def measure_observations(
    obs: Sequence[Observation], calibration: MfrmCalibration, *, attribute: bool = True
) -> SessionMeasure:
    """EAP θ for one person's observations against a fixed calibration, with its Shapley
    attribution across dimensions unless ``attribute`` is False."""
    if calibration.status == "insufficient_data" or calibration.sigma is None:
        return SessionMeasure(status="not_calibrated", reason=calibration.reason,
                              calibration_status=calibration.status)
    cmap = calibration.category_map
    usable: list[tuple[str, float, int]] = []
    observed: list[int] = []
    missing: list[str] = []
    for o in obs:
        if o.category not in cmap:
            # A category never seen in calibration maps to the nearest calibrated one.
            nearest = min(cmap, key=lambda c, x=o.category: abs(c - x))
            cat = cmap[nearest]
        else:
            cat = cmap[o.category]
        off, miss = calibration.offset(o.scenario, o.item, o.rater)
        if any(m.startswith(("scenario:", "item:")) for m in miss):
            missing.extend(miss)
            continue
        missing.extend(miss)  # uncalibrated rater → mean severity (0), flagged
        usable.append((o.item, off, cat))
        observed.append(o.category)
    if not usable:
        return SessionMeasure(
            status="insufficient_evidence",
            reason="no observation on a calibrated scenario and dimension",
            calibration_status=calibration.status,
            uncalibrated_facets=sorted(set(missing)),
        )
    theta, psd = _eap([(off, cat) for _, off, cat in usable], calibration)
    sigma = calibration.sigma
    return SessionMeasure(
        status="measured",
        calibration_status=calibration.status,
        theta=round(theta, 4),
        psd=round(psd, 4),
        percentile=round(_phi(theta / sigma), 4),
        n_obs=len(usable),
        uncalibrated_facets=sorted(set(missing)),
        attribution_version=ATTRIBUTION_VERSION if attribute else None,
        contributions=shapley_contributions(usable, calibration, observed) if attribute else [],
    )


def measure_fingerprint(
    fingerprint: dict[str, Any], scenario_id: str, calibration: MfrmCalibration
) -> SessionMeasure:
    return measure_observations(
        observations_from_fingerprint("_", scenario_id, fingerprint), calibration
    )
