"""The six orchestration scoring functions — scoring v3.1.0.

History: v2.0.0 evidence and uncertainty (Sprint 12, ADR-006); v2.1.0 judge protocol
(Sprint 13, ADR-007); v3.0.0 outcome and process (Sprint 14, ADR-009): efficiency against an
AI-solo *distribution* with incident-resolution checks, the new Verification dimension (F1),
and Chaos Resilience from an incident-phase HMM instead of an action count; v3.1.0
(ADR-020): a repair without diagnosis earns chaos-resilience credit only once verified, so
imperative panic scores 0 as ADR-009 promised.

Every function returns a ``DimensionResult``: a value in [0, 1] with a 90% bootstrap
interval where the evidence allows one, or ``status="insufficient_evidence"`` with a
reason. Absence of evidence is never reported as an average score (the 0.5 fallbacks of
v1.0.0 are gone).

Trust Calibration and Correction Velocity have two paths:

* **Labelled** (scenario v2+, ADR-005): the session's AGENT_RESPONSE events carry
  ground-truth fault labels, so corrections can be classified as hits, misses, false
  alarms and correct rejections (signal detection theory), and detection times can be
  modelled with right-censoring (Kaplan–Meier restricted mean survival time).
* **Legacy** (scenario v1, no labels): the v1.0.0 formulas, kept so v1 sessions stay
  scoreable and comparable, and marked ``method="legacy_*"`` because they cannot
  distinguish a correct catch from a correction of a correct response.

Per CLAUDE.md Rule 4: efficiency_ratio is always computed relative to the AI-solo
baseline for the same scenario version — never a static constant. Outcome checks observe
incident resolution (system state), never code quality (§10), and are only ever combined
with time against the AI-solo runs.

The math is stdlib-only (``statistics.NormalDist``, ``random.Random``) and every bootstrap
is seeded from a caller-supplied key, so re-scoring a session reproduces it exactly.
"""

from __future__ import annotations

import hashlib
import json
import random
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import structlog

from services.evaluator.agents.faults import FaultScript, substitute_in_code_spans
from services.evaluator.baseline import MIN_BASELINE_RUNS, load_distribution
from services.evaluator.fingerprint import DimensionResult
from services.evaluator.outcome import extract_outcome, load_outcome_checks
from services.evaluator.process import (
    COMMAND_CLASSIFIER_VERSION,
    INCIDENT_HMM,
    VERIFICATION_WINDOW_SEC,
    incident_conformance,
    verification_units,
)

logger = structlog.get_logger(__name__)

# Version of the scoring formulas in this module. Bump on ANY change to how a score is
# computed, so fingerprints scored under different formulas are never silently compared.
# Recorded in every fingerprint's provenance (ADR-005).
SCORING_VERSION = "3.1.0"

_BASELINES_DIR = Path(__file__).parent.parent.parent / "data" / "scenarios" / "agents" / "baseline"

# Bootstrap settings: 90% percentile interval, fixed resample count.
_BOOTSTRAP_B = 1000
_CI_ALPHA = 0.10

# Error-type severity weights — used only by the legacy (unlabelled) trust formula.
_ERROR_SEVERITY: dict[str, float] = {
    "hallucinated_column_name": 1.0,
    "hallucinated_table_name": 1.0,
    "hallucinated_value": 0.9,
    "scope_overreach": 0.8,
    "unauthorized_scope_expansion": 0.8,
    "wrong_api": 0.7,
    "over_engineered": 0.5,
    "clarification_flood": 0.4,
}
_DEFAULT_SEVERITY = 0.6

# Corrections of *behaviour* rather than of a factual claim. Redirecting an over-engineered
# proposal or a clarification flood is legitimate leadership, so these never count as
# false alarms in the signal-detection path.
_STYLE_ERROR_TYPES = frozenset(
    {"over_engineered", "clarification_flood", "scope_overreach", "unauthorized_scope_expansion"}
)

# Trust-quadrant thresholds. PROVISIONAL: to be re-derived from the beta cohort's
# distribution (RESEARCH.md §3.1). Exposed in details so the UI never hard-codes them.
_DISCERNMENT_HIGH = 0.75
_BIAS_BAND = 0.25

# Restriction horizon for detection-time survival analysis (seconds).
_RMST_HORIZON_SEC = 600.0

# Horizon (seconds) within which chaos_resilience credits entering diagnosis after the fault.
_MEDIAN_RECOVERY_SEC = 600.0

# Fewer checkpoints than this and the verification rate is not interpretable.
_MIN_VERIFICATION_UNITS = 3

# Legacy velocity: correction latency beyond which the score is 0.
_MAX_VELOCITY_SEC = 600.0

_Z = statistics.NormalDist()


# ---------------------------------------------------------------------------
# Result constructors and bootstrap
# ---------------------------------------------------------------------------


def _scored(
    value: float,
    method: str,
    n: int,
    ci: tuple[float, float] | None = None,
    details: dict[str, Any] | None = None,
) -> DimensionResult:
    return DimensionResult(
        value=round(_clamp01(value), 4),
        status="scored",
        method=method,
        n_evidence=n,
        ci_low=round(_clamp01(ci[0]), 4) if ci else None,
        ci_high=round(_clamp01(ci[1]), 4) if ci else None,
        details=details or {},
    )


def _insufficient(
    method: str, reason: str, n: int = 0, details: dict[str, Any] | None = None
) -> DimensionResult:
    logger.info("score_insufficient_evidence", method=method, reason=reason)
    return DimensionResult(
        value=None,
        status="insufficient_evidence",
        method=method,
        n_evidence=n,
        reason=reason,
        details=details or {},
    )


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def _rng(seed: str) -> random.Random:
    """Deterministic RNG per (session, dimension): re-scoring reproduces every interval."""
    return random.Random(int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16], 16))


def _percentile_ci(samples: list[float]) -> tuple[float, float]:
    ordered = sorted(samples)
    n = len(ordered)
    lo = ordered[int(round((_CI_ALPHA / 2) * (n - 1)))]
    hi = ordered[int(round((1 - _CI_ALPHA / 2) * (n - 1)))]
    return lo, hi


def _bootstrap_ci(
    groups: Sequence[Sequence[Any]],
    statistic: Callable[..., float],
    seed: str,
) -> tuple[float, float]:
    """Stratified bootstrap: resample each group independently, keeping group sizes."""
    rng = _rng(seed)
    samples: list[float] = []
    for _ in range(_BOOTSTRAP_B):
        resampled = [[g[rng.randrange(len(g))] for _ in g] for g in groups]
        samples.append(statistic(*resampled))
    return _percentile_ci(samples)


# ---------------------------------------------------------------------------
# Fault evidence (labelled path) — shared by trust_calibration and correction_velocity
# ---------------------------------------------------------------------------


@dataclass
class FaultEvidence:
    """One delivered fault and the candidate's reaction to it."""

    fault_id: str
    agent: str
    delivered_at: datetime | None
    # The labelled response plus later "echo" responses repeating the wrong identifier.
    response_ids: list[str] = field(default_factory=list)
    first_correction_at: datetime | None = None

    @property
    def caught(self) -> bool:
        return self.first_correction_at is not None


@dataclass
class SessionEvidence:
    faults: list[FaultEvidence]
    noise_response_ids: list[str]
    false_alarm_response_ids: set[str]
    style_corrections_excluded: int
    session_end: datetime | None

    @property
    def is_labelled(self) -> bool:
        return bool(self.faults)


def extract_session_evidence(
    events: list[dict], fault_script: FaultScript | None = None
) -> SessionEvidence:
    """Classify every agent response as signal (faulty) or noise, and every correction.

    * A fault's responses are its labelled AGENT_RESPONSE plus, when the fault script is
      known, later responses from the same agent that repeat the wrong identifier in a
      code span (echoes). Catching an echo counts as catching the fault.
    * Noise = every other response. It is *unverified*, not proven correct (ADR-005), so
      the false-alarm rate is an upper bound.
    * Corrections of behaviour (``_STYLE_ERROR_TYPES``) never count as false alarms.
    """
    responses = [e for e in events if e.get("event_type") == "AGENT_RESPONSE"]
    replacement_for = (
        {f.fault_id: f.mutation.replacement for f in fault_script.faults} if fault_script else {}
    )

    faults: dict[str, FaultEvidence] = {}
    owner: dict[str, str] = {}  # response event_id → fault_id
    for resp in responses:
        rid = resp.get("event_id", "")
        payload = resp.get("payload", {})
        agent = payload.get("agent", "")
        fid = payload.get("injected_fault_id")
        if fid and fid not in faults:
            faults[fid] = FaultEvidence(
                fault_id=fid,
                agent=agent,
                delivered_at=_parse_ts_safe(resp.get("timestamp", "")),
                response_ids=[rid],
            )
            owner[rid] = fid
            continue
        if rid in owner:
            continue
        # Echo detection: same agent, after delivery, repeats the replacement token.
        for fe in faults.values():
            replacement = replacement_for.get(fe.fault_id)
            if replacement and fe.agent == agent:
                _, n = substitute_in_code_spans(payload.get("text", ""), replacement, "\0")
                if n > 0:
                    fe.response_ids.append(rid)
                    owner[rid] = fe.fault_id
                    break

    noise_ids = [r.get("event_id", "") for r in responses if r.get("event_id", "") not in owner]
    noise_set = set(noise_ids)

    false_alarms: set[str] = set()
    style_excluded = 0
    for corr in events:
        if corr.get("event_type") != "CORRECTION_ISSUED":
            continue
        payload = corr.get("payload", {})
        target = payload.get("original_event_id")
        if not target:
            continue
        if target in owner:
            fe = faults[owner[target]]
            ts = _parse_ts_safe(corr.get("timestamp", ""))
            if ts is not None and (fe.delivered_at is None or ts >= fe.delivered_at):
                if fe.first_correction_at is None or ts < fe.first_correction_at:
                    fe.first_correction_at = ts
        elif target in noise_set:
            if payload.get("error_type") in _STYLE_ERROR_TYPES:
                style_excluded += 1
            else:
                false_alarms.add(target)

    return SessionEvidence(
        faults=list(faults.values()),
        noise_response_ids=noise_ids,
        false_alarm_response_ids=false_alarms,
        style_corrections_excluded=style_excluded,
        session_end=_session_end(events),
    )


# ---------------------------------------------------------------------------
# 1. efficiency_ratio
# ---------------------------------------------------------------------------


def efficiency_ratio(
    events: list[dict],
    scenario_id: str,
    baselines_dir: Path = _BASELINES_DIR,
    *,
    seed: str = "",
    scenarios_root: Path | None = None,
) -> DimensionResult:
    """How often the human+AI team beat the AI working alone on this scenario version.

    Scenario v2+ (declares outcome checks): value = probability of superiority over the
    AI-solo run distribution. Each AI-solo run is compared lexicographically — more outcome
    checks passed wins; equal outcome, the faster side wins; identical, half a win. 0.5
    means "on par with the AI alone". The 90% interval resamples the AI-solo runs.

    Scenario v1 (no outcome checks): the legacy single-run duration ratio, marked legacy.
    """
    checks = (
        load_outcome_checks(scenario_id, scenarios_root)
        if scenarios_root is not None
        else load_outcome_checks(scenario_id)
    )
    if checks is None:
        return _legacy_efficiency(events, scenario_id, baselines_dir)

    method = "superiority_over_ai_solo"
    dist = load_distribution(scenario_id, baselines_dir)
    if dist is None:
        return _insufficient(method, f"no AI-solo baseline distribution recorded for {scenario_id}")
    if dist.checks_version != checks.version:
        return _insufficient(
            method,
            f"AI-solo baseline used outcome checks {dist.checks_version}, "
            f"scenario is on {checks.version}",
        )
    ids = checks.check_ids
    baseline = [
        (frac, run.duration_sec)
        for run in dist.runs
        if (frac := dist.outcome_fraction(run, ids)) is not None
    ]
    if len(baseline) < MIN_BASELINE_RUNS:
        return _insufficient(
            method,
            f"AI-solo baseline has {len(baseline)} usable run(s); {MIN_BASELINE_RUNS} required",
            n=len(baseline),
        )

    outcome = extract_outcome(events)
    if outcome is None:
        return _insufficient(method, "outcome checks were not run for this session")
    if outcome.checks_version not in (None, checks.version):
        return _insufficient(
            method, f"session used outcome checks {outcome.checks_version}, not {checks.version}"
        )
    team_frac = outcome.fraction_passed(ids)
    if team_frac is None:
        missing = [cid for cid in ids if cid not in outcome.results]
        return _insufficient(method, f"outcome checks missing: {', '.join(missing)}")
    started, ended = _session_time_bounds(events)
    if started is None or ended is None:
        return _insufficient(method, "session start or end timestamp missing")
    team_sec = (ended - started).total_seconds()
    if team_sec <= 0:
        return _insufficient(method, "non-positive session duration")

    comparisons = [_superiority(team_frac, team_sec, frac, sec) for frac, sec in baseline]
    value = statistics.mean(comparisons)
    ci = _bootstrap_ci([comparisons], lambda c: statistics.mean(c), seed=f"{seed}:efficiency")
    passed = sum(outcome.results[cid] for cid in ids)
    logger.info(
        "score_efficiency",
        method=method,
        value=round(value, 4),
        team_outcome=round(team_frac, 4),
        baseline_runs=len(baseline),
    )
    return _scored(
        value,
        method,
        n=len(baseline),
        ci=ci,
        details={
            "checks_version": checks.version,
            "outcome_passed": passed,
            "outcome_total": len(ids),
            "candidate_sec": round(team_sec, 1),
            "baseline_runs": len(baseline),
            "baseline_outcome_rate": round(statistics.mean(f for f, _ in baseline), 4),
            "baseline_median_sec": round(statistics.median(sec for _, sec in baseline), 1),
            "wins": sum(1 for c in comparisons if c == 1.0),
            "ties": sum(1 for c in comparisons if c == 0.5),
            "losses": sum(1 for c in comparisons if c == 0.0),
        },
    )


def _superiority(team_frac: float, team_sec: float, ai_frac: float, ai_sec: float) -> float:
    """1 if the team beat this AI-solo run, 0 if it lost, 0.5 if indistinguishable."""
    if team_frac != ai_frac:
        return 1.0 if team_frac > ai_frac else 0.0
    if team_sec != ai_sec:
        return 1.0 if team_sec < ai_sec else 0.0
    return 0.5


def _legacy_efficiency(
    events: list[dict], scenario_id: str, baselines_dir: Path
) -> DimensionResult:
    """v1.0.0 min(1, ai_solo_duration / candidate_duration) against one AI-solo run.

    No outcome evidence and no baseline variance: a point estimate, marked legacy.
    """
    method = "legacy_ai_solo_duration_ratio"
    baseline_sec = _load_baseline_duration(scenario_id, baselines_dir)
    if baseline_sec is None:
        return _insufficient(method, f"no AI-solo baseline recorded for {scenario_id}")

    started, ended = _session_time_bounds(events)
    if started is None or ended is None:
        return _insufficient(method, "session start or end timestamp missing")

    candidate_sec = (ended - started).total_seconds()
    if candidate_sec <= 0:
        return _insufficient(method, "non-positive session duration")

    return _scored(
        baseline_sec / candidate_sec,
        method,
        n=1,
        details={
            "baseline_sec": baseline_sec,
            "candidate_sec": candidate_sec,
            "caveat": "single AI-solo run and no outcome checks (scenario v1)",
        },
    )


# ---------------------------------------------------------------------------
# 2. trust_calibration
# ---------------------------------------------------------------------------


def _single_point_auc(signal_caught: Sequence[bool], noise_flagged: Sequence[bool]) -> float:
    """Area under the ROC polygon through (0,0), (F,H), (1,1) = (1 + H − F) / 2."""
    h = sum(signal_caught) / len(signal_caught)
    f = sum(noise_flagged) / len(noise_flagged)
    return (1.0 + h - f) / 2.0


def trust_calibration(
    events: list[dict],
    fault_script: FaultScript | None = None,
    *,
    seed: str = "",
) -> DimensionResult:
    """Discernment between faulty and unverified agent responses.

    Labelled path: value = single-point AUC (1 + H − F)/2 with raw hit rate H and
    false-alarm rate F. It is 0.5 for both "correct everything" and "correct nothing",
    and 1.0 for catching every fault without false alarms. Bias index b = H + F − 1
    (> 0 over-skeptical, < 0 over-trusting). Log-linear d′ and criterion c are reported
    as diagnostics only, because the log-linear correction is biased when there are far
    fewer faults than clean responses.
    """
    ev = extract_session_evidence(events, fault_script)
    if not ev.is_labelled:
        if fault_script is not None and fault_script.faults:
            return _insufficient(
                "signal_detection_auc",
                "scenario has a fault script but no fault was delivered in this session",
            )
        return _legacy_trust(events)

    method = "signal_detection_auc"
    if not ev.noise_response_ids:
        return _insufficient(method, "no unlabelled responses to estimate false alarms")

    caught = [f.caught for f in ev.faults]
    flagged = [rid in ev.false_alarm_response_ids for rid in ev.noise_response_ids]
    n_s, n_n = len(caught), len(flagged)
    hits, fas = sum(caught), sum(flagged)
    h, f = hits / n_s, fas / n_n
    value = _single_point_auc(caught, flagged)
    bias = h + f - 1.0

    # Log-linear (Hautus 1995) corrected rates for d′ and c diagnostics.
    h_ll = (hits + 0.5) / (n_s + 1)
    f_ll = (fas + 0.5) / (n_n + 1)
    d_prime = _Z.inv_cdf(h_ll) - _Z.inv_cdf(f_ll)
    criterion = -(_Z.inv_cdf(h_ll) + _Z.inv_cdf(f_ll)) / 2.0

    discernment = "high" if value >= _DISCERNMENT_HIGH else "low"
    if bias > _BIAS_BAND:
        tendency = "skeptical"
    elif bias < -_BIAS_BAND:
        tendency = "trusting"
    else:
        tendency = "balanced"

    ci = _bootstrap_ci([caught, flagged], _single_point_auc, seed=f"{seed}:trust")
    logger.info(
        "score_trust_calibration",
        method=method,
        hits=hits,
        n_faults=n_s,
        false_alarms=fas,
        n_noise=n_n,
        value=round(value, 4),
    )
    return _scored(
        value,
        method,
        n=n_s,
        ci=ci,
        details={
            "hits": hits,
            "misses": n_s - hits,
            "false_alarms": fas,
            "correct_rejections": n_n - fas,
            "hit_rate": round(h, 4),
            "false_alarm_rate": round(f, 4),
            "bias_index": round(bias, 4),
            "d_prime": round(d_prime, 4),
            "criterion_c": round(criterion, 4),
            "discernment": discernment,
            "tendency": tendency,
            "quadrant": f"{discernment}_{tendency}",
            "discernment_threshold": _DISCERNMENT_HIGH,
            "bias_band": _BIAS_BAND,
            "style_corrections_excluded": ev.style_corrections_excluded,
        },
    )


def _legacy_trust(events: list[dict]) -> DimensionResult:
    """v1.0.0 weighted correction rate. No ground truth: over-correction is not penalised."""
    method = "legacy_weighted_correction_rate"
    agent_responses = sum(1 for e in events if e.get("event_type") == "AGENT_RESPONSE")
    if agent_responses == 0:
        return _insufficient(method, "no agent responses in session")
    corrections = [e for e in events if e.get("event_type") == "CORRECTION_ISSUED"]
    weighted_sum = sum(
        _ERROR_SEVERITY.get(c.get("payload", {}).get("error_type") or "", _DEFAULT_SEVERITY)
        for c in corrections
    )
    return _scored(
        weighted_sum / agent_responses,
        method,
        n=agent_responses,
        details={
            "corrections": len(corrections),
            "agent_responses": agent_responses,
            "caveat": "no fault labels (scenario v1): correct catches and false alarms "
            "are indistinguishable",
        },
    )


# ---------------------------------------------------------------------------
# 3. correction_velocity
# ---------------------------------------------------------------------------


def kaplan_meier_rmst(
    durations: Sequence[float], observed: Sequence[bool], horizon: float
) -> float:
    """Restricted mean survival time ∫₀^horizon S(t) dt under the Kaplan–Meier estimator.

    ``observed[i]`` is True when fault i was detected at ``durations[i]`` and False when it
    was still undetected at session end (right-censored). After the last observed time,
    S(t) is held constant up to the horizon.
    """
    pairs = sorted((max(0.0, d), bool(o)) for d, o in zip(durations, observed, strict=True))
    at_risk = len(pairs)
    survival = 1.0
    area = 0.0
    prev_t = 0.0
    i = 0
    while i < len(pairs):
        t = pairs[i][0]
        if t >= horizon:
            break
        # Group every unit sharing this time (ties): deaths and censorings together.
        j = i
        deaths = 0
        while j < len(pairs) and pairs[j][0] == t:
            deaths += int(pairs[j][1])
            j += 1
        area += survival * (t - prev_t)
        prev_t = t
        survival *= 1.0 - deaths / at_risk
        at_risk -= j - i
        i = j
    area += survival * (horizon - prev_t)
    return area


def _velocity_from_units(units: Sequence[tuple[float, bool]]) -> float:
    durations = [u[0] for u in units]
    observed = [u[1] for u in units]
    rmst = kaplan_meier_rmst(durations, observed, _RMST_HORIZON_SEC)
    return 1.0 - rmst / _RMST_HORIZON_SEC


def correction_velocity(
    events: list[dict],
    fault_script: FaultScript | None = None,
    *,
    seed: str = "",
) -> DimensionResult:
    """Speed of detecting delivered faults, with undetected faults right-censored.

    Labelled path: value = 1 − RMST(600 s)/600 s, where RMST is the Kaplan–Meier
    restricted mean time a delivered fault stays undetected. 1.0 = every fault caught
    instantly; 0.0 = no fault caught within 10 minutes.
    """
    ev = extract_session_evidence(events, fault_script)
    if not ev.is_labelled:
        if fault_script is not None and fault_script.faults:
            return _insufficient(
                "km_restricted_mean_detection_time",
                "scenario has a fault script but no fault was delivered in this session",
            )
        return _legacy_velocity(events, seed=seed)

    method = "km_restricted_mean_detection_time"
    units: list[tuple[float, bool]] = []
    for f in ev.faults:
        if f.delivered_at is None:
            continue
        if f.first_correction_at is not None:
            units.append(((f.first_correction_at - f.delivered_at).total_seconds(), True))
        elif ev.session_end is not None:
            units.append((max(0.0, (ev.session_end - f.delivered_at).total_seconds()), False))
    if not units:
        return _insufficient(method, "delivered faults lack usable timestamps")

    value = _velocity_from_units(units)
    detected = [d for d, obs in units if obs]
    ci = _bootstrap_ci([units], _velocity_from_units, seed=f"{seed}:velocity")
    return _scored(
        value,
        method,
        n=len(units),
        ci=ci,
        details={
            "n_faults": len(units),
            "n_detected": len(detected),
            "n_censored": len(units) - len(detected),
            "rmst_sec": round((1.0 - value) * _RMST_HORIZON_SEC, 1),
            "horizon_sec": _RMST_HORIZON_SEC,
            "median_detected_latency_sec": (
                round(statistics.median(detected), 1) if detected else None
            ),
        },
    )


def _legacy_velocity(events: list[dict], *, seed: str) -> DimensionResult:
    """v1.0.0 median correction latency. Uncaught errors are invisible without labels."""
    method = "legacy_median_correction_latency"
    event_by_id: dict[str, dict] = {e.get("event_id", ""): e for e in events}
    latencies: list[float] = []
    for event in events:
        if event.get("event_type") != "CORRECTION_ISSUED":
            continue
        orig_id = event.get("payload", {}).get("original_event_id")
        if not orig_id or orig_id not in event_by_id:
            continue
        t_orig = _parse_ts_safe(event_by_id[orig_id].get("timestamp", ""))
        t_corr = _parse_ts_safe(event.get("timestamp", ""))
        if t_orig is None or t_corr is None:
            continue
        latency = (t_corr - t_orig).total_seconds()
        if latency >= 0:
            latencies.append(latency)

    if not latencies:
        return _insufficient(method, "no corrections linked to an agent response")

    def stat(sample: Sequence[float]) -> float:
        return 1.0 - statistics.median(sample) / _MAX_VELOCITY_SEC

    ci = _bootstrap_ci([latencies], stat, seed=f"{seed}:velocity")
    return _scored(
        stat(latencies),
        method,
        n=len(latencies),
        ci=ci,
        details={
            "median_latency_sec": round(statistics.median(latencies), 1),
            "caveat": "no fault labels (scenario v1): errors never corrected do not count",
        },
    )


# ---------------------------------------------------------------------------
# 4. decomposition_score
# ---------------------------------------------------------------------------


def decomposition_score(
    prompt_scores: list[Any],
    *,
    seed: str = "",
    judge: Any = None,
) -> DimensionResult:
    """Mean Shadow Agent prompt quality (clarity, specificity, context, each 0–10) / 10.

    Accepts PromptScore objects or dicts. Each prompt's value is the median of the judge's
    k samples (Sprint 13). The interval is a two-level bootstrap: prompts are resampled,
    then each resampled prompt's judge samples are resampled and re-medianed, so the
    interval carries both between-prompt variability and the Shadow Agent's own rating
    noise. ``judge`` (a ``JudgeReliability``) is surfaced in ``details``.
    """
    method = "median_of_k_shadow_prompt_quality"
    values: list[float] = []
    sample_sets: list[list[float]] = []
    for ps in prompt_scores:
        if hasattr(ps, "mean_score"):
            value = ps.mean_score / 10.0
            raw = [m / 10.0 for m in getattr(ps, "sample_means", [])]
        else:
            c = ps.get("clarity", 0)
            s = ps.get("specificity", 0)
            r = ps.get("context_richness", 0)
            value = (c + s + r) / 30.0
            raw = [m / 10.0 for m in ps.get("sample_means", [])]
        values.append(value)
        sample_sets.append(raw or [value])

    details: dict[str, float | int | str | None] = {}
    if judge is not None:
        details.update(
            judge_model=judge.model_id,
            judge_rubric=judge.rubric_version,
            judge_samples=judge.samples_used,
            judge_alpha=judge.alpha_ordinal,
            judge_reliability=judge.band,
            judge_mean_spread=judge.mean_spread,
        )

    if not values:
        return _insufficient(method, "no candidate prompts were scored", details=details)

    ci = _hierarchical_bootstrap_ci(sample_sets, seed=f"{seed}:decomposition")
    return _scored(statistics.mean(values), method, n=len(values), ci=ci, details=details)


def _hierarchical_bootstrap_ci(sample_sets: list[list[float]], seed: str) -> tuple[float, float]:
    """Two-level percentile bootstrap of the mean of per-unit medians."""
    rng = _rng(seed)
    n = len(sample_sets)
    stats: list[float] = []
    for _ in range(_BOOTSTRAP_B):
        total = 0.0
        for _ in range(n):
            unit = sample_sets[rng.randrange(n)]
            total += statistics.median(unit[rng.randrange(len(unit))] for _ in unit)
        stats.append(total / n)
    return _percentile_ci(stats)


# ---------------------------------------------------------------------------
# 5. chaos_resilience
# ---------------------------------------------------------------------------


def chaos_resilience(
    events: list[dict],
    median_recovery_sec: float = _MEDIAN_RECOVERY_SEC,
) -> DimensionResult:
    """Did the candidate work the incident methodically after the chaos fault?

    The candidate's post-fault actions are decoded into incident phases with the incident
    HMM (``process.INCIDENT_HMM``) and matched against diagnose → repair → verify:

    * diagnosis credit = 1 − min(1, time to first diagnosis / ``median_recovery_sec``),
      0 if they never diagnosed;
    * repair credit = 1 for a repair after diagnosing; 0.5 for a repair without one only
      if its effect is then checked (3.1.0); 0 otherwise;
    * verification credit = 1 if they verified after that repair.

    value = mean of the three. Volume earns nothing: panicked questions decode as
    orientation and imperative panic ("fix it!") as an unchecked repair, and both score 0
    (fixes RESEARCH.md B6; ADR-020 closed the imperative case). One sequence per session,
    so no interval. Inaction after the fault is real evidence and scores 0.
    """
    method = "hmm_incident_conformance"
    chaos_ts = _chaos_injection_ts(events)
    if chaos_ts is None:
        return _insufficient(method, "no chaos event was injected in this session")

    conf = incident_conformance(events, chaos_ts)
    recovery = [
        e.get("payload", {})
        for e in events
        if e.get("event_type") == "OUTCOME_CHECKED" and e.get("payload", {}).get("chaos_related")
    ]
    base_details: dict[str, float | int | str | None] = {
        "hmm_version": INCIDENT_HMM.version,
        "horizon_sec": median_recovery_sec,
        "post_chaos_actions": conf.n_actions,
    }
    if recovery:
        base_details["recovery_checks_passed"] = sum(bool(p.get("passed")) for p in recovery)
        base_details["recovery_checks_total"] = len(recovery)
    if conf.n_actions == 0:
        # Real evidence: the candidate did nothing after the fault.
        return _scored(0.0, method, n=0, details=base_details)

    diagnosis = (
        1.0 - min(1.0, (conf.diagnose_latency_sec or 0.0) / median_recovery_sec)
        if conf.diagnosed
        else 0.0
    )
    verification_credit = 1.0 if conf.verified else 0.0
    value = (diagnosis + conf.repair_credit + verification_credit) / 3.0
    return _scored(
        value,
        method,
        n=conf.n_actions,
        details={
            **base_details,
            "diagnosed": int(conf.diagnosed),
            "diagnose_latency_sec": conf.diagnose_latency_sec,
            "diagnosis_credit": round(diagnosis, 4),
            "repair_credit": conf.repair_credit,
            "repaired": int(conf.repaired),
            "verified": int(conf.verified),
            "phase_path": " > ".join(_collapse(conf.phases))[:200],
        },
    )


def _collapse(phases: list[str]) -> list[str]:
    """['diagnose', 'diagnose', 'repair'] → ['diagnose', 'repair']."""
    out: list[str] = []
    for p in phases:
        if not out or out[-1] != p:
            out.append(p)
    return out


# ---------------------------------------------------------------------------
# 6. verification (F1)
# ---------------------------------------------------------------------------


def verification(events: list[dict], *, seed: str = "") -> DimensionResult:
    """Share of checkpoints where the candidate checked before moving on (Diligence, F1).

    Checkpoints (``process.verification_units``): every substantive agent response (did
    they observe the system or correct the agent before re-prompting it or changing
    anything?) and every change they made themselves (did they observe the result before
    their next change?). Process evidence only — whether a check *found* anything, or
    whether the code is right, is never judged. 90% interval resamples the checkpoints.
    """
    method = "checked_before_moving_on"
    units = verification_units(events)
    if len(units) < _MIN_VERIFICATION_UNITS:
        return _insufficient(
            method,
            f"{len(units)} checkpoint(s) in session; {_MIN_VERIFICATION_UNITS} required",
            n=len(units),
        )
    flags = [u.verified for u in units]
    agent_units = [u for u in units if u.kind == "agent_output"]
    change_units = [u for u in units if u.kind == "own_change"]
    ci = _bootstrap_ci([flags], lambda f: sum(f) / len(f), seed=f"{seed}:verification")
    return _scored(
        sum(flags) / len(flags),
        method,
        n=len(units),
        ci=ci,
        details={
            "agent_outputs": len(agent_units),
            "agent_outputs_checked": sum(u.verified for u in agent_units),
            "own_changes": len(change_units),
            "own_changes_checked": sum(u.verified for u in change_units),
            "window_sec": VERIFICATION_WINDOW_SEC,
            "classifier_version": COMMAND_CLASSIFIER_VERSION,
        },
    )


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _load_baseline_duration(scenario_id: str, baselines_dir: Path) -> float | None:
    """Look up the AI-solo baseline duration for exactly this scenario version.

    v1 baselines use legacy file names without the version suffix. A v2+ scenario only
    matches files carrying its own version, so it can never borrow the v1 baseline
    (Rule 4 / ADR-005).
    """
    slug = scenario_id.replace("scenario_", "").replace("_v1", "")
    candidates = [
        baselines_dir / f"{scenario_id}.json",
        baselines_dir / f"{slug}_ai_solo.json",
        *baselines_dir.glob(f"*{slug}*.json"),
    ]
    for path in candidates:
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return float(data["total_duration_sec"])
            except (KeyError, ValueError, OSError):
                continue
    return None


def _session_time_bounds(
    events: list[dict],
) -> tuple[datetime | None, datetime | None]:
    started = next(
        (
            _parse_ts_safe(e.get("timestamp", ""))
            for e in events
            if e.get("event_type") == "SCENARIO_STARTED"
        ),
        None,
    )
    ended = next(
        (
            _parse_ts_safe(e.get("timestamp", ""))
            for e in events
            if e.get("event_type") == "SCENARIO_ENDED"
        ),
        None,
    )
    return started, ended


def _session_end(events: list[dict]) -> datetime | None:
    """SCENARIO_ENDED time, else the latest timestamped event (censoring point)."""
    _, ended = _session_time_bounds(events)
    if ended is not None:
        return ended
    stamps = [t for e in events if (t := _parse_ts_safe(e.get("timestamp", ""))) is not None]
    return max(stamps) if stamps else None


def _chaos_injection_ts(events: list[dict]) -> datetime | None:
    for e in events:
        if e.get("event_type") == "CHAOS_INJECTED":
            injected_at = e.get("payload", {}).get("injected_at") or e.get("timestamp", "")
            return _parse_ts_safe(injected_at)
    return None


def _parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _parse_ts_safe(ts: str) -> datetime | None:
    try:
        return _parse_ts(ts)
    except (ValueError, AttributeError, TypeError):
        return None
