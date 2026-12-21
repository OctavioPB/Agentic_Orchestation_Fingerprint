/**
 * Plain-language labels for form assignment (Sprint 26/27, ADR-022).
 * Shared by the Assignment page and the session's assignment record.
 */
import type { AssignmentPool, ExclusionReason, FormCalibration, FormEligibility } from '@/services/api';

export const CALIBRATION_LABEL: Record<FormCalibration, string> = {
  parent: 'Parent scenario',
  parallel: 'Parallel form',
  undetermined: 'Not yet shown parallel',
  not_calibrated: 'Not calibrated',
  different: 'Different difficulty',
};

export const POOL_LABEL: Record<AssignmentPool, string> = {
  operational: 'Operational',
  field_test: 'Field test',
};

export const REASON_LABEL: Record<ExclusionReason, string> = {
  qa_not_passed: 'Variant has not passed QA review',
  no_ai_solo_baseline: 'Fewer AI-solo runs than required',
  already_taken: 'Candidate already took this form',
  seen_domain_pack: 'Candidate already saw this domain',
  different_difficulty: 'Calibrated as a different difficulty',
  not_yet_parallel: 'Not yet shown parallel (field test off)',
};

/** Text and ink for a form's outcome. The text always carries the meaning; colour only repeats it. */
export function outcomeOf(f: FormEligibility): { text: string; color: string } {
  if (f.pool === 'operational') return { text: 'Eligible · operational', color: '#0D5C3A' };
  if (f.pool === 'field_test') return { text: 'Eligible · field test', color: '#7A4F00' };
  return {
    text: `Excluded · ${f.reason ? REASON_LABEL[f.reason] : 'no reason recorded'}`,
    color: '#7A1E1E',
  };
}
