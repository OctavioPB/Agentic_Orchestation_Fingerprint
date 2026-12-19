"""Latent profile analysis (LPA) of orchestration scores (Sprint 16, ADR-012).

Data-driven styles to replace, once there is a cohort, the four theoretical style clusters
(RESEARCH.md §3.5):

* **Model.** A Gaussian mixture with class-varying *diagonal* covariances (the classic LPA
  specification) over the candidates' dimension scores, standardised per dimension.
* **How many profiles.** k = 1..``MAX_PROFILES`` fitted with several deterministic restarts;
  the smallest BIC wins among solutions whose smallest profile holds at least
  ``MIN_PROFILE_SHARE`` of the candidates. The four theoretical styles may not appear.
* **Soft membership.** A candidate is "72 % profile 1 / 21 % profile 3", not a hard label.
  Missing dimensions are marginalised out (exact for diagonal covariances).
* **Labels are descriptive.** "high verification, low efficiency_ratio" — read off the
  profile means, never a judgement and never a hiring signal (CLAUDE.md §10).
* **Sample size.** Not fitted below ``MIN_PERSONS_EXPLORATORY`` candidates; ``exploratory``
  below ``MIN_PERSONS_CALIBRATED``.

Pure Python (no numpy). Never changes a score or the fingerprint's ``style_cluster``.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from services.evaluator.mfrm import DIMENSIONS, MIN_PERSONS_CALIBRATED, MIN_PERSONS_EXPLORATORY

LPA_VERSION = "lpa-1"
MAX_PROFILES = 6
MIN_PROFILE_SHARE = 0.05
MIN_DIMENSION_COVERAGE = 0.8
RESTARTS = 8
LABEL_Z = 0.5
_VAR_FLOOR = 1e-3
_LOG_2PI = math.log(2 * math.pi)

Status = Literal["calibrated", "exploratory", "insufficient_data"]


class Profile(BaseModel):
    profile_id: int  # 1 = largest
    label: str
    share: float
    means: dict[str, float]  # original score units
    sds: dict[str, float]
    z_means: dict[str, float]


class ModelChoice(BaseModel):
    k: int
    log_likelihood: float
    bic: float
    min_share: float
    entropy: float | None
    admissible: bool


class ProfileModel(BaseModel):
    version: str = LPA_VERSION
    tenant_id: str = ""
    scenario_id: str | None = None
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    status: Status
    reason: str | None = None
    n_persons: int
    n_excluded: int = 0
    dimensions: list[str] = Field(default_factory=list)
    center: dict[str, float] = Field(default_factory=dict)
    scale: dict[str, float] = Field(default_factory=dict)
    k: int | None = None
    entropy: float | None = None
    profiles: list[Profile] = Field(default_factory=list)
    choices: list[ModelChoice] = Field(default_factory=list)
    # Internal parameters in standardised units, for membership().
    weights: list[float] = Field(default_factory=list)
    mu: list[list[float]] = Field(default_factory=list)
    var: list[list[float]] = Field(default_factory=list)


class Membership(BaseModel):
    status: Literal["assigned", "insufficient_evidence", "not_calibrated"]
    reason: str | None = None
    version: str = LPA_VERSION
    model_status: Status | None = None
    probabilities: dict[int, float] = Field(default_factory=dict)
    top_profile: int | None = None
    top_label: str | None = None
    n_dimensions: int = 0


# ---------------------------------------------------------------------------
# Gaussian mixture (diagonal) — EM
# ---------------------------------------------------------------------------


def _log_density(x: Sequence[float | None], mu: Sequence[float], var: Sequence[float]) -> float:
    total = 0.0
    for xi, m, v in zip(x, mu, var, strict=True):
        if xi is None:
            continue
        total -= 0.5 * (_LOG_2PI + math.log(v) + (xi - m) ** 2 / v)
    return total


def _logsumexp(vals: Sequence[float]) -> float:
    m = max(vals)
    return m + math.log(sum(math.exp(v - m) for v in vals))


def _kmeanspp(data: list[list[float]], k: int, rng: random.Random) -> list[list[float]]:
    centers = [list(rng.choice(data))]
    while len(centers) < k:
        d2 = [
            min(sum((a - b) ** 2 for a, b in zip(x, c, strict=True)) for c in centers) for x in data
        ]
        total = sum(d2)
        if total <= 0:
            centers.append(list(rng.choice(data)))
            continue
        u = rng.random() * total
        acc = 0.0
        for x, d in zip(data, d2, strict=True):
            acc += d
            if acc >= u:
                centers.append(list(x))
                break
    return centers


def _em(
    data: list[list[float]], k: int, rng: random.Random, max_iter: int = 300, tol: float = 1e-6
) -> tuple[float, list[float], list[list[float]], list[list[float]], list[list[float]]]:
    n, d = len(data), len(data[0])
    mu = _kmeanspp(data, k, rng)
    var = [[1.0] * d for _ in range(k)]
    weights = [1.0 / k] * k
    prev = -math.inf
    resp: list[list[float]] = []
    ll = -math.inf
    for _ in range(max_iter):
        # E
        resp = []
        ll = 0.0
        for x in data:
            logs = [
                math.log(max(weights[j], 1e-300)) + _log_density(x, mu[j], var[j]) for j in range(k)
            ]
            z = _logsumexp(logs)
            ll += z
            resp.append([math.exp(v - z) for v in logs])
        if ll - prev < tol * abs(ll):
            break
        prev = ll
        # M
        for j in range(k):
            nj = sum(r[j] for r in resp)
            if nj < 1e-8:
                mu[j] = list(rng.choice(data))
                var[j] = [1.0] * d
                weights[j] = 1e-3
                continue
            weights[j] = nj / n
            mu[j] = [
                sum(r[j] * x[i] for r, x in zip(resp, data, strict=True)) / nj for i in range(d)
            ]
            var[j] = [
                max(
                    sum(r[j] * (x[i] - mu[j][i]) ** 2 for r, x in zip(resp, data, strict=True))
                    / nj,
                    _VAR_FLOOR,
                )
                for i in range(d)
            ]
        s = sum(weights)
        weights = [w / s for w in weights]
    return ll, weights, mu, var, resp


def _entropy(resp: list[list[float]], k: int) -> float | None:
    if k < 2:
        return None
    h = -sum(p * math.log(p) for r in resp for p in r if p > 0)
    return 1 - h / (len(resp) * math.log(k))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _label(z: Mapping[str, float]) -> str:
    high = [d for d, v in sorted(z.items(), key=lambda kv: -kv[1]) if v >= LABEL_Z]
    low = [d for d, v in sorted(z.items(), key=lambda kv: kv[1]) if v <= -LABEL_Z]
    parts = [f"high {d}" for d in high] + [f"low {d}" for d in low]
    return ", ".join(parts) if parts else "near average on every dimension"


def fit_profiles(
    vectors: Mapping[str, Mapping[str, float | None]],
    *,
    tenant_id: str = "",
    scenario_id: str | None = None,
    max_profiles: int = MAX_PROFILES,
    restarts: int = RESTARTS,
    seed: int = 16,
) -> ProfileModel:
    """``vectors``: person → {dimension: score in [0, 1] or None}."""
    n_all = len(vectors)
    base = {"tenant_id": tenant_id, "scenario_id": scenario_id}
    coverage = {
        dim: sum(v.get(dim) is not None for v in vectors.values()) / n_all if n_all else 0.0
        for dim in DIMENSIONS
    }
    dims = [d for d in DIMENSIONS if coverage[d] >= MIN_DIMENSION_COVERAGE]
    rows = [
        [float(v[d]) for d in dims]  # type: ignore[arg-type]
        for v in vectors.values()
        if dims and all(v.get(d) is not None for d in dims)
    ]
    n = len(rows)
    if n < MIN_PERSONS_EXPLORATORY or len(dims) < 2:
        return ProfileModel(
            status="insufficient_data",
            reason=(
                f"{n} candidates with complete scores on {len(dims)} dimensions; at least "
                f"{MIN_PERSONS_EXPLORATORY} candidates and 2 dimensions are needed"
            ),
            n_persons=n,
            n_excluded=n_all - n,
            dimensions=dims,
            **base,
        )
    center = [sum(r[i] for r in rows) / n for i in range(len(dims))]
    scale = [
        max(math.sqrt(sum((r[i] - center[i]) ** 2 for r in rows) / n), 1e-6)
        for i in range(len(dims))
    ]
    data = [[(r[i] - center[i]) / scale[i] for i in range(len(dims))] for r in rows]

    rng = random.Random(seed)
    choices: list[ModelChoice] = []
    best: tuple[float, int, tuple] | None = None
    for k in range(1, max_profiles + 1):
        if k > n // 10:
            break
        fits = [_em(data, k, random.Random(rng.random())) for _ in range(1 if k == 1 else restarts)]
        ll, w, mu, var, resp = max(fits, key=lambda f: f[0])
        n_params = (k - 1) + 2 * k * len(dims)
        bic = -2 * ll + n_params * math.log(n)
        min_share = min(w)
        admissible = min_share >= MIN_PROFILE_SHARE
        ent = _entropy(resp, k)
        choices.append(
            ModelChoice(
                k=k,
                log_likelihood=round(ll, 3),
                bic=round(bic, 3),
                min_share=round(min_share, 4),
                entropy=round(ent, 4) if ent is not None else None,
                admissible=admissible,
            )
        )
        if admissible and (best is None or bic < best[0]):
            best = (bic, k, (w, mu, var, ent))
    assert best is not None  # k = 1 is always admissible
    _, k, (w, mu, var, ent) = best
    order = sorted(range(k), key=lambda j: -w[j])
    profiles = []
    for pid, j in enumerate(order, start=1):
        z = {d: round(mu[j][i], 3) for i, d in enumerate(dims)}
        profiles.append(
            Profile(
                profile_id=pid,
                label=_label(z),
                share=round(w[j], 4),
                means={d: round(center[i] + scale[i] * mu[j][i], 4) for i, d in enumerate(dims)},
                sds={d: round(scale[i] * math.sqrt(var[j][i]), 4) for i, d in enumerate(dims)},
                z_means=z,
            )
        )
    status: Status = "calibrated" if n >= MIN_PERSONS_CALIBRATED else "exploratory"
    return ProfileModel(
        status=status,
        reason=None
        if status == "calibrated"
        else (f"fewer than {MIN_PERSONS_CALIBRATED} candidates; profiles are exploratory"),
        n_persons=n,
        n_excluded=n_all - n,
        dimensions=dims,
        center={d: round(center[i], 6) for i, d in enumerate(dims)},
        scale={d: round(scale[i], 6) for i, d in enumerate(dims)},
        k=k,
        entropy=round(ent, 4) if ent is not None else None,
        profiles=profiles,
        choices=choices,
        weights=[w[j] for j in order],
        mu=[mu[j] for j in order],
        var=[var[j] for j in order],
        **base,
    )


def membership(scores: Mapping[str, float | None], model: ProfileModel) -> Membership:
    if model.status == "insufficient_data" or not model.profiles:
        return Membership(status="not_calibrated", reason=model.reason, model_status=model.status)
    x: list[float | None] = []
    for d in model.dimensions:
        v = scores.get(d)
        x.append(None if v is None else (float(v) - model.center[d]) / model.scale[d])
    used = sum(v is not None for v in x)
    if used == 0:
        return Membership(
            status="insufficient_evidence",
            model_status=model.status,
            reason="no score on the profile dimensions",
        )
    logs = [
        math.log(w) + _log_density(x, m, v)
        for w, m, v in zip(model.weights, model.mu, model.var, strict=True)
    ]
    z = _logsumexp(logs)
    probs = {
        p.profile_id: round(math.exp(lg - z), 4) for p, lg in zip(model.profiles, logs, strict=True)
    }
    top = max(probs, key=lambda pid: probs[pid])
    return Membership(
        status="assigned",
        model_status=model.status,
        probabilities=probs,
        top_profile=top,
        top_label=model.profiles[top - 1].label,
        n_dimensions=used,
    )
