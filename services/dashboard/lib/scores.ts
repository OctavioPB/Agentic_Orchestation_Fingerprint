/**
 * Shared presentation rules for scores (scoring v2.0.0+; six dimensions since 3.0.0).
 *
 * Two rules every view must follow:
 *  1. A null score means "insufficient evidence". Never render it as 0 %.
 *  2. Two candidates are only "different" on a dimension when both are scored and their
 *     90 % intervals do not overlap (or, without intervals, the gap is ≥ 3 points).
 */
import type { DimensionResult, Fingerprint, ScoreKey, Scores } from '@/services/api';

export const SCORE_KEYS: ScoreKey[] = [
  'efficiency_ratio',
  'trust_calibration',
  'correction_velocity',
  'decomposition_score',
  'chaos_resilience',
  'verification',
];

export const INSUFFICIENT_LABEL = 'Insufficient evidence';

/** "73%" or "—" for a null score. */
export function pct(value: number | null | undefined): string {
  return value == null ? '—' : `${Math.round(value * 100)}%`;
}

export function detailOf(fp: Fingerprint, key: ScoreKey): DimensionResult | undefined {
  return fp.score_details?.[key];
}

/** "90% CI 62–88", or null when the dimension has no interval. */
export function intervalLabel(r: DimensionResult | undefined): string | null {
  if (!r || r.ci_low == null || r.ci_high == null) return null;
  return `90% CI ${Math.round(r.ci_low * 100)}–${Math.round(r.ci_high * 100)}`;
}

export function isLegacy(r: DimensionResult | undefined): boolean {
  return !!r && r.method.startsWith('legacy_');
}

export type DimensionComparison =
  | { kind: 'insufficient' }
  | { kind: 'tied'; delta: number }
  | { kind: 'overlap'; delta: number }
  | { kind: 'lead'; winner: 'A' | 'B'; delta: number };

const TIE_THRESHOLD = 0.03;

export function compareDimension(
  a: number | null,
  b: number | null,
  ra?: DimensionResult,
  rb?: DimensionResult,
): DimensionComparison {
  if (a == null || b == null) return { kind: 'insufficient' };
  const delta = a - b;
  if (Math.abs(delta) < TIE_THRESHOLD) return { kind: 'tied', delta };
  if (
    ra?.ci_low != null && ra?.ci_high != null &&
    rb?.ci_low != null && rb?.ci_high != null &&
    ra.ci_low <= rb.ci_high && rb.ci_low <= ra.ci_high
  ) {
    return { kind: 'overlap', delta };
  }
  return { kind: 'lead', winner: delta >= 0 ? 'A' : 'B', delta };
}

function scoringMajor(fp: Fingerprint): string | null {
  const v = fp.provenance?.scoring_version;
  return v ? v.split('.')[0] : null;
}

/**
 * Why two fingerprints should not be compared number for number (empty = comparable).
 * Mirrors services/evaluator/comparability.py: different major scoring versions use
 * different formulas, and different scenarios differ in difficulty.
 */
export function comparabilityIssues(a: Fingerprint, b: Fingerprint): string[] {
  const issues: string[] = [];
  if (a.scenario_id !== b.scenario_id) {
    issues.push(`different scenarios (${a.scenario_id} vs ${b.scenario_id}) differ in difficulty`);
  }
  const ma = scoringMajor(a);
  const mb = scoringMajor(b);
  if (ma == null || mb == null) {
    issues.push('one session predates scoring provenance, so its formulas are unknown');
  } else if (ma !== mb) {
    issues.push(
      `scored with different scoring versions (${a.provenance?.scoring_version} vs ${b.provenance?.scoring_version}); re-score the older session first`,
    );
  }
  return issues;
}

/** One line on how a fingerprint was scored, for headers and printouts. */
export function provenanceLine(fp: Fingerprint): string | null {
  const p = fp.provenance;
  if (!p) return null;
  const parts = [`Scoring ${p.scoring_version}`];
  if (p.shadow_model_id) {
    parts.push(
      `Shadow Agent ${p.shadow_model_id}${p.shadow_samples ? ` × ${p.shadow_samples}` : ''}`,
    );
  }
  if (p.scenario_version) parts.push(`scenario ${p.scenario_version}`);
  return parts.join(' · ');
}

/** Mean over the dimensions scored in BOTH fingerprints, so missing evidence never counts as 0. */
export function comparableAverages(a: Scores, b: Scores): { avgA: number; avgB: number; n: number } {
  const keys = SCORE_KEYS.filter((k) => a[k] != null && b[k] != null);
  if (keys.length === 0) return { avgA: 0, avgB: 0, n: 0 };
  const mean = (s: Scores) => keys.reduce((acc, k) => acc + (s[k] as number), 0) / keys.length;
  return { avgA: mean(a), avgB: mean(b), n: keys.length };
}

/** Trust profile from the signal-detection path, or null for legacy/older fingerprints. */
export interface TrustProfile {
  auc: number;
  hitRate: number;
  falseAlarmRate: number;
  biasIndex: number;
  discernment: string;
  tendency: string;
  discernmentThreshold: number;
  biasBand: number;
  hits: number;
  faults: number;
  falseAlarms: number;
  cleanResponses: number;
}

export function trustProfile(fp: Fingerprint): TrustProfile | null {
  const r = detailOf(fp, 'trust_calibration');
  if (!r || r.value == null || r.method !== 'signal_detection_auc') return null;
  const d = r.details;
  const num = (k: string): number => (typeof d[k] === 'number' ? (d[k] as number) : 0);
  return {
    auc: r.value,
    hitRate: num('hit_rate'),
    falseAlarmRate: num('false_alarm_rate'),
    biasIndex: num('bias_index'),
    discernment: String(d.discernment ?? ''),
    tendency: String(d.tendency ?? ''),
    discernmentThreshold: num('discernment_threshold') || 0.75,
    biasBand: num('bias_band') || 0.25,
    hits: num('hits'),
    faults: num('hits') + num('misses'),
    falseAlarms: num('false_alarms'),
    cleanResponses: num('false_alarms') + num('correct_rejections'),
  };
}

/**
 * Shadow Agent self-consistency for a dimension rated by it (Decomposition, Sprint 13).
 * Returns null when the dimension was not rated by the Shadow Agent or predates the protocol.
 */
export function judgeNote(
  detail: DimensionResult | undefined,
): { text: string; tooltip: string; warn: boolean } | null {
  const band = detail?.details.judge_reliability;
  if (typeof band !== 'string') return null;
  const alpha = detail?.details.judge_alpha;
  const k = detail?.details.judge_samples;
  const alphaText = typeof alpha === 'number' ? `α ${alpha.toFixed(2)}` : 'α n/a';
  const warn = band === 'low' || band === 'unknown';
  return {
    text: `${warn ? 'Inconsistent rating · ' : 'Rater consistency '}${alphaText}${typeof k === 'number' ? ` · k=${k}` : ''}`,
    tooltip:
      'Agreement between the Shadow Agent’s repeated ratings of this session (Krippendorff’s α, ordinal). ' +
      '≥ 0.80 decision-grade; 0.67–0.80 exploratory; below 0.67 read this score as tentative.',
    warn,
  };
}

/** Post-chaos incident checklist from the HMM conformance path (scoring 3.0.0). */
export interface ChaosChecklist {
  diagnosed: boolean;
  diagnoseLatencySec: number | null;
  repairCredit: number;
  repaired: boolean;
  verified: boolean;
  phasePath: string;
  recovery: { passed: number; total: number } | null;
}

export function chaosChecklist(fp: Fingerprint): ChaosChecklist | null {
  const r = detailOf(fp, 'chaos_resilience');
  if (!r || r.value == null || r.method !== 'hmm_incident_conformance') return null;
  const d = r.details;
  const num = (k: string): number | null => (typeof d[k] === 'number' ? (d[k] as number) : null);
  const total = num('recovery_checks_total');
  return {
    diagnosed: num('diagnosed') === 1,
    diagnoseLatencySec: num('diagnose_latency_sec'),
    repairCredit: num('repair_credit') ?? 0,
    // Since scoring 3.1.0 a repair can be observed yet earn no credit; older fingerprints
    // only carry the credit.
    repaired: 'repaired' in d ? num('repaired') === 1 : (num('repair_credit') ?? 0) > 0,
    verified: num('verified') === 1,
    phasePath: String(d.phase_path ?? ''),
    recovery: total ? { passed: num('recovery_checks_passed') ?? 0, total } : null,
  };
}

/** Plain-language reading of the efficiency dimension for its method. */
export function efficiencyNote(fp: Fingerprint): string {
  const r = detailOf(fp, 'efficiency_ratio');
  if (r?.method === 'superiority_over_ai_solo') {
    const n = r.details.baseline_runs;
    return (
      `Share of ${typeof n === 'number' ? n : ''} AI-solo runs the candidate's team beat — ` +
      'more incident checks resolved first, then faster. 50 % means on par with the AI alone.'
    );
  }
  return (
    'Legacy (scenario v1): AI-solo duration divided by the candidate\'s duration, against a ' +
    'single AI-solo run and without outcome checks.'
  );
}
