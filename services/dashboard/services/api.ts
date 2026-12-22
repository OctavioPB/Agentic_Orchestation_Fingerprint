/**
 * Typed API layer for the orchid REST API.
 * All responses validated with Zod before use in components.
 * No fetch() calls allowed directly in components — always use this module.
 */
import { z } from 'zod';

const BASE = process.env.NEXT_PUBLIC_ORCHID_API_URL ?? 'http://localhost:8000';

// ---------------------------------------------------------------------------
// Zod schemas (mirror Pydantic models in services/api/)
// ---------------------------------------------------------------------------

// A score is null when the session produced insufficient evidence for that dimension
// (scoring v2.0.0). Never coerce null to 0 — it means "unknown", not "bad".
export const ScoresSchema = z.object({
  efficiency_ratio: z.number().nullable(),
  trust_calibration: z.number().nullable(),
  correction_velocity: z.number().nullable(),
  decomposition_score: z.number().nullable(),
  chaos_resilience: z.number().nullable(),
  // Sixth dimension since scoring 3.0.0 (Sprint 14); absent on older fingerprints.
  verification: z.number().nullable().default(null),
});
export type Scores = z.infer<typeof ScoresSchema>;
export type ScoreKey = keyof Scores;

/** Per-dimension value, 90% interval, status and evidence (mirrors DimensionResult). */
export const DimensionResultSchema = z.object({
  value: z.number().nullable(),
  status: z.enum(['scored', 'insufficient_evidence']),
  method: z.string(),
  n_evidence: z.number().default(0),
  ci_low: z.number().nullable().optional(),
  ci_high: z.number().nullable().optional(),
  reason: z.string().nullable().optional(),
  details: z.record(z.union([z.number(), z.string(), z.null()])).default({}),
});
export type DimensionResult = z.infer<typeof DimensionResultSchema>;

export const ProvenanceSchema = z.object({
  scoring_version: z.string(),
  scenario_version: z.string().nullable().optional(),
  fault_script_version: z.string().nullable().optional(),
  shadow_model_id: z.string().optional(),
  shadow_rubric_version: z.string().nullable().optional(),
  shadow_samples: z.number().nullable().optional(),
});

const ReliabilityBandSchema = z.enum(['high', 'adequate', 'low', 'unknown']);
export type ReliabilityBand = z.infer<typeof ReliabilityBandSchema>;

/** Shadow Agent self-consistency on one session (Sprint 13, ADR-007). */
export const JudgeReliabilitySchema = z.object({
  model_id: z.string(),
  rubric_version: z.string(),
  samples_requested: z.number(),
  samples_used: z.number(),
  n_units: z.number().default(0),
  alpha_ordinal: z.number().nullable().optional(),
  band: ReliabilityBandSchema,
  mean_spread: z.number().nullable().optional(),
  style_agreement: z.number().nullable().optional(),
});
export type JudgeReliability = z.infer<typeof JudgeReliabilitySchema>;
export type Provenance = z.infer<typeof ProvenanceSchema>;

export const GraphNodeSchema = z.object({
  id: z.string(),
  label: z.string(),
  node_type: z.enum(['human', 'agent']),
  agent_name: z.string().nullable().optional(),  // null on the human node (assembler output)
});
export type GraphNode = z.infer<typeof GraphNodeSchema>;

export const GraphEdgeSchema = z.object({
  source: z.string(),
  target: z.string(),
  message_count: z.number(),
  correction_count: z.number(),
  avg_latency_ms: z.number().nullable().optional(),
});
export type GraphEdge = z.infer<typeof GraphEdgeSchema>;

export const InteractionGraphSchema = z.object({
  nodes: z.array(GraphNodeSchema),
  edges: z.array(GraphEdgeSchema),
});
export type InteractionGraphData = z.infer<typeof InteractionGraphSchema>;

/** One run of consecutive actions decoded into the same incident phase (F8). */
export const StrategySegmentSchema = z.object({
  phase: z.string(),
  start_sec: z.number(),
  end_sec: z.number(),
  n_actions: z.number(),
});
export type StrategySegment = z.infer<typeof StrategySegmentSchema>;

/** Incident-phase map of a session (scoring 3.0.0, Sprint 14, ADR-009). */
export const StrategyMapSchema = z.object({
  model_version: z.string(),
  phases: z.array(z.string()),
  reference_path: z.array(z.string()),
  segments: z.array(StrategySegmentSchema).default([]),
  transitions: z.record(z.record(z.number())).default({}),
  phase_share: z.record(z.number()).default({}),
  n_actions: z.number().default(0),
  session_sec: z.number().nullable().optional(),
  chaos_at_sec: z.number().nullable().optional(),
});
export type StrategyMapData = z.infer<typeof StrategyMapSchema>;

/** One citable fact about a session (Sprint 19, ADR-015). */
export const EvidenceItemSchema = z.object({
  id: z.string(),
  kind: z.string(),
  label: z.string(),
  event_ids: z.array(z.string()).default([]),
  at_sec: z.number().nullable().optional(),
});
export type EvidenceItem = z.infer<typeof EvidenceItemSchema>;

/** How the narrative report was checked against session evidence (Sprint 19, ADR-015). */
export const ReportGroundingSchema = z.object({
  version: z.string(),
  status: z.enum(['grounded', 'fallback']),
  claims_total: z.number().default(0),
  claims_kept: z.number().default(0),
  removed: z.array(z.object({ rule: z.string(), cited: z.array(z.string()).default([]) })).default([]),
  reviewer: z.enum(['off', 'applied', 'failed']).default('off'),
  evidence: z.array(EvidenceItemSchema).default([]),
});
export type ReportGrounding = z.infer<typeof ReportGroundingSchema>;

export const FingerprintSchema = z.object({
  session_id: z.string(),
  candidate_id: z.string(),
  scenario_id: z.string(),
  scores: ScoresSchema,
  style_cluster: z.enum(['architect', 'executor', 'debugger', 'delegator']).nullable().optional(),
  reasoning_trace: z.array(z.string()).default([]),
  interaction_graph: InteractionGraphSchema,
  benchmark_delta: z.number().nullable().optional(),
  report_markdown: z.string().default(''),
  assembled_at: z.string().nullable().optional(),
  // Absent on fingerprints assembled before scoring v2.0.0 and on demo/seed fixtures.
  score_details: z.record(DimensionResultSchema).optional(),
  provenance: ProvenanceSchema.nullable().optional(),
  // Absent before scoring 2.1.0 (Sprint 13).
  judge_reliability: JudgeReliabilitySchema.nullable().optional(),
  // Absent before scoring 3.0.0 (Sprint 14) or when the session has no candidate actions.
  strategy_map: StrategyMapSchema.nullable().optional(),
  // Absent before Sprint 19 and on offline re-scores whose report was not regenerated.
  report_grounding: ReportGroundingSchema.nullable().optional(),
  // Full evidence catalogue (Sprint 20). Absent before Sprint 20.
  evidence_version: z.string().nullable().optional(),
  evidence: z.array(EvidenceItemSchema).optional(),
});
export type Fingerprint = z.infer<typeof FingerprintSchema>;

export const SessionSchema = z.object({
  session_id: z.string(),
  candidate_id: z.string(),
  scenario_id: z.string(),
  tenant_id: z.string(),
  state: z.enum(['created', 'active', 'completed']),
  started_at: z.string(),
  ended_at: z.string().nullable().optional(),
  candidate_name: z.string().nullable().optional(),
  // Set when orchid chose the form from a template (Sprint 26, ADR-022).
  assignment_id: z.string().nullable().optional(),
});
export type Session = z.infer<typeof SessionSchema>;

export const ScoringSignalSchema = z.object({
  dimension: z.string(),
  signal: z.string(),
});

export const ScenarioSchema = z.object({
  scenario_id: z.string(),
  name: z.string(),
  version: z.string().default('v1'),
  difficulty: z.string().default('medium'),
  description: z.string().default(''),
  chaos_component: z.string().nullable().optional(),
  chaos_trigger_min: z.number().nullable().optional(),
  max_duration_min: z.number().nullable().optional(),
  violations_count: z.number().nullable().optional(),
  expected_resolution_steps: z.number().nullable().optional(),
  ai_solo_steps: z.number().nullable().optional(),
  ai_solo_duration_sec: z.number().nullable().optional(),
  ai_solo_violations_found: z.number().nullable().optional(),
  scoring_signals: z.array(ScoringSignalSchema).default([]),
});
export type Scenario = z.infer<typeof ScenarioSchema>;

// ---------------------------------------------------------------------------
// Request helpers
// ---------------------------------------------------------------------------

function authHeaders(token: string, tenantId: string): HeadersInit {
  return {
    Authorization: `Bearer ${token}`,
    'X-Tenant-ID': tenantId,
    'Content-Type': 'application/json',
  };
}

async function apiFetch<T>(
  path: string,
  // Input type unknown: schemas with .default() accept less than they return.
  schema: z.ZodType<T, z.ZodTypeDef, unknown>,
  token: string,
  tenantId: string,
  options: RequestInit = {},
): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    ...options,
    headers: { ...authHeaders(token, tenantId), ...options.headers },
  });
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`API ${res.status}: ${text}`);
  }
  const json = await res.json();
  return schema.parse(json);
}

// ---------------------------------------------------------------------------
// API functions
// ---------------------------------------------------------------------------

export async function getSessions(token: string, tenantId: string): Promise<Session[]> {
  return apiFetch('/sessions', z.array(SessionSchema), token, tenantId);
}

export async function getSession(
  sessionId: string,
  token: string,
  tenantId: string,
): Promise<Session> {
  return apiFetch(`/sessions/${sessionId}`, SessionSchema, token, tenantId);
}

export async function getFingerprint(
  sessionId: string,
  token: string,
  tenantId: string,
): Promise<Fingerprint> {
  return apiFetch(`/sessions/${sessionId}/fingerprint`, FingerprintSchema, token, tenantId);
}

export async function getScenarios(token: string, tenantId: string): Promise<Scenario[]> {
  return apiFetch('/scenarios', z.array(ScenarioSchema), token, tenantId);
}

// ---------------------------------------------------------------------------
// Calibration Studio (Sprint 13, F5 MVP)
// ---------------------------------------------------------------------------

export const SUB_DIMENSIONS = ['clarity', 'specificity', 'context_richness'] as const;
export type SubDimension = (typeof SUB_DIMENSIONS)[number];

export const CalibrationItemSchema = z.object({
  item_id: z.string(),
  scenario: z.string(),
  agent: z.string(),
  prompt: z.string(),
});
export type CalibrationItem = z.infer<typeof CalibrationItemSchema>;

export const CalibrationItemsSchema = z.object({
  set_version: z.string(),
  rubric_version: z.string(),
  sub_dimensions: z.array(z.string()),
  items: z.array(CalibrationItemSchema),
});
export type CalibrationItems = z.infer<typeof CalibrationItemsSchema>;

export const SmeRatingSchema = z.object({
  rater_id: z.string(),
  item_id: z.string(),
  clarity: z.number(),
  specificity: z.number(),
  context_richness: z.number(),
});
export type SmeRating = z.infer<typeof SmeRatingSchema>;

const AgreementSchema = z.object({
  alpha: z.number().nullable(),
  band: ReliabilityBandSchema,
  n_units: z.number(),
});
export type Agreement = z.infer<typeof AgreementSchema>;

const SubScoresSchema = z.record(z.number().nullable());

export const CalibrationReportSchema = z.object({
  set_version: z.string(),
  status: z.enum(['collecting', 'ready']),
  status_reason: z.string(),
  n_items: z.number(),
  n_raters: z.number(),
  n_items_rated: z.number(),
  n_items_multi_rated: z.number(),
  sme: AgreementSchema,
  judge_vs_sme: AgreementSchema.nullable(),
  judge_minus_sme: z.number().nullable(),
  by_sub_dimension: z.array(
    z.object({
      sub_dimension: z.string(),
      sme: AgreementSchema,
      judge_vs_sme: AgreementSchema.nullable(),
      judge_minus_sme: z.number().nullable(),
    }),
  ),
  judge_run: z
    .object({
      model_id: z.string(),
      rubric_version: z.string(),
      samples: z.number(),
      run_at: z.string(),
    })
    .nullable(),
  thresholds: z.record(z.number()),
  items: z.array(
    z.object({
      item_id: z.string(),
      n_raters: z.number(),
      sme_median: SubScoresSchema,
      judge_median: SubScoresSchema.nullable(),
    }),
  ),
  // Pairwise (Bradley–Terry) audit against the SME consensus, aggregates only (ADR-021).
  pairwise: z
    .object({
      model_id: z.string(),
      anchor_version: z.string(),
      run_at: z.string(),
      n_comparisons: z.number(),
      position_consistency: z.number().nullable(),
      vs_sme_spearman: z.number().nullable(),
      vs_sme_bracket_hit_rate: z.number().nullable(),
      by_sub_dimension: z.record(z.number().nullable()),
      flags: z.array(z.string()),
    })
    .nullable()
    .optional(),
});
export type CalibrationReport = z.infer<typeof CalibrationReportSchema>;

export async function getCalibrationItems(
  version: string,
  token: string,
  tenantId: string,
): Promise<CalibrationItems> {
  return apiFetch(`/calibration/${version}/items`, CalibrationItemsSchema, token, tenantId);
}

export async function getCalibrationRatings(
  version: string,
  raterId: string,
  token: string,
  tenantId: string,
): Promise<SmeRating[]> {
  const res = await apiFetch(
    `/calibration/${version}/ratings?rater_id=${encodeURIComponent(raterId)}`,
    z.object({ ratings: z.array(SmeRatingSchema) }),
    token,
    tenantId,
  );
  return res.ratings;
}

export async function putCalibrationRating(
  version: string,
  rating: SmeRating,
  token: string,
  tenantId: string,
): Promise<SmeRating> {
  return apiFetch(`/calibration/${version}/ratings`, SmeRatingSchema, token, tenantId, {
    method: 'PUT',
    body: JSON.stringify(rating),
  });
}

export async function getCalibrationReport(
  version: string,
  raterId: string | null,
  token: string,
  tenantId: string,
): Promise<CalibrationReport> {
  const q = raterId ? `?rater_id=${encodeURIComponent(raterId)}` : '';
  return apiFetch(`/calibration/${version}/report${q}`, CalibrationReportSchema, token, tenantId);
}

// ---------------------------------------------------------------------------
// Compliance (Sprint 15, F4/F7, ADR-010)
// ---------------------------------------------------------------------------

export const ImpactRowSchema = z.object({
  dimension: z.string(),
  axis: z.string(),
  category: z.string(),
  n: z.number(),
  scoring_rate: z.number(),
  impact_ratio: z.number().nullable(),
  excluded_small: z.boolean(),
  below_four_fifths: z.boolean(),
  unstable: z.boolean(),
});
export type ImpactRow = z.infer<typeof ImpactRowSchema>;

export const CompliancePackSchema = z.object({
  version: z.string(),
  tenant_id: z.string(),
  scenario_id: z.string(),
  generated_at: z.string(),
  disclaimer: z.string(),
  bias_audit: z.object({
    status: z.enum(['available', 'no_report']),
    generated_at: z.string().nullable(),
    fairness_version: z.string().nullable(),
    n_candidates: z.number(),
    n_self_identified: z.number(),
    exploratory: z.boolean(),
    unknown_by_dimension: z.record(z.string(), z.number()),
    rows: z.array(ImpactRowSchema),
    flags: z.array(z.string()),
    data_source: z.string(),
  }),
  model_card: z.object({
    scoring_version: z.string(),
    scenario_id: z.string(),
    scenario_version: z.string().nullable(),
    persona_version: z.string().nullable(),
    fault_script_version: z.string().nullable(),
    outcome_checks_version: z.string().nullable(),
    shadow_model_id: z.string(),
    shadow_rubric_version: z.string(),
    shadow_prompt_sha256: z.string(),
    report_model_id: z.string(),
    ai_solo_baseline_runs: z.number(),
    dimensions: z.record(z.string(), z.object({ construct: z.string(), method: z.string() })),
    does_not: z.array(z.string()),
    limitations: z.array(z.string()),
    human_oversight: z.string(),
  }),
  annex_iv: z.array(
    z.object({
      heading: z.string(),
      status: z.enum(['filled', 'provider_input', 'deployer_input']),
      content: z.string(),
    }),
  ),
  candidate_notice_markdown: z.string(),
  markdown: z.string(),
});
export type CompliancePack = z.infer<typeof CompliancePackSchema>;

export const CandidateReportSchema = z.object({
  version: z.string(),
  session_id: z.string(),
  scenario_id: z.string(),
  generated_at: z.string(),
  dimensions: z.array(
    z.object({
      dimension: z.string(),
      title: z.string(),
      what_it_measures: z.string(),
      band: z.enum(['strength', 'on_track', 'focus_area', 'not_assessed']),
      observation: z.string(),
      suggestion: z.string(),
    }),
  ),
  approach: z.string().nullable(),
  about: z.array(z.string()),
  markdown: z.string(),
});
export type CandidateReport = z.infer<typeof CandidateReportSchema>;

export async function getCompliancePack(
  scenarioId: string,
  token: string,
  tenantId: string,
): Promise<CompliancePack> {
  return apiFetch(
    `/compliance/pack/${encodeURIComponent(scenarioId)}`,
    CompliancePackSchema,
    token,
    tenantId,
  );
}

export async function runFairnessReport(
  scenarioId: string,
  token: string,
  tenantId: string,
): Promise<{ n_candidates: number }> {
  return apiFetch(
    `/compliance/fairness/${encodeURIComponent(scenarioId)}/run`,
    z.object({ n_candidates: z.number() }).passthrough(),
    token,
    tenantId,
    { method: 'POST' },
  );
}

export async function getCandidateReport(
  sessionId: string,
  token: string,
  tenantId: string,
): Promise<CandidateReport> {
  return apiFetch(
    `/sessions/${encodeURIComponent(sessionId)}/candidate-report`,
    CandidateReportSchema,
    token,
    tenantId,
  );
}

// ---------------------------------------------------------------------------
// Demo auth (no authentication required)
// ---------------------------------------------------------------------------

export const DemoTokenSchema = z.object({
  token: z.string(),
  tenant_id: z.string(),
  seeded: z.boolean(),
  admin_key: z.string(),
});
export type DemoToken = z.infer<typeof DemoTokenSchema>;

export async function getDemoToken(): Promise<DemoToken> {
  const res = await fetch(`${BASE}/auth/demo-token`);
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`Demo token error ${res.status}: ${text}`);
  }
  return DemoTokenSchema.parse(await res.json());
}

// ---------------------------------------------------------------------------
// Admin API (X-Admin-Key auth, no tenant JWT required)
// ---------------------------------------------------------------------------

export const TenantSummarySchema = z.object({
  tenant_id: z.string(),
  session_count: z.number(),
  candidate_count: z.number(),
});
export type TenantSummary = z.infer<typeof TenantSummarySchema>;

export const SeedResponseSchema = z.object({
  tenants_created: z.number(),
  sessions_created: z.number(),
  fingerprints_created: z.number(),
  tenant_ids: z.array(z.string()),
});
export type SeedResponse = z.infer<typeof SeedResponseSchema>;

function adminHeaders(adminKey: string): HeadersInit {
  return { 'X-Admin-Key': adminKey, 'Content-Type': 'application/json' };
}

async function adminFetch<T>(
  path: string,
  schema: z.ZodType<T>,
  adminKey: string,
  options: RequestInit = {},
): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    ...options,
    headers: { ...adminHeaders(adminKey), ...options.headers },
  });
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`Admin API ${res.status}: ${text}`);
  }
  const json = await res.json();
  return schema.parse(json);
}

export async function getAdminTenants(adminKey: string): Promise<TenantSummary[]> {
  return adminFetch('/admin/tenants', z.array(TenantSummarySchema), adminKey);
}

export async function seedSyntheticData(
  adminKey: string,
  tenantCount: number,
  sessionsPerTenant: number,
): Promise<SeedResponse> {
  return adminFetch('/admin/seed', SeedResponseSchema, adminKey, {
    method: 'POST',
    body: JSON.stringify({ tenant_count: tenantCount, sessions_per_tenant: sessionsPerTenant }),
  });
}

export async function deleteAdminTenant(adminKey: string, tenantId: string): Promise<void> {
  const res = await fetch(`${BASE}/admin/tenants/${encodeURIComponent(tenantId)}`, {
    method: 'DELETE',
    headers: adminHeaders(adminKey),
  });
  if (!res.ok && res.status !== 204) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`Admin API ${res.status}: ${text}`);
  }
}

// ─── Psychometrics (Sprint 16, ADR-012) ──────────────────────────────────────

const FacetElementSchema = z.object({
  element: z.string(),
  measure: z.number(),
  se: z.number().nullable(),
  n_obs: z.number(),
  infit: z.number().nullable(),
  outfit: z.number().nullable(),
  misfit: z.boolean(),
});
export type FacetElement = z.infer<typeof FacetElementSchema>;

const CalibrationStatusSchema = z.enum(['calibrated', 'exploratory', 'insufficient_data']);

const ProfileModelSchema = z.object({
  status: CalibrationStatusSchema,
  reason: z.string().nullable(),
  n_persons: z.number(),
  n_excluded: z.number(),
  dimensions: z.array(z.string()),
  k: z.number().nullable(),
  entropy: z.number().nullable(),
  profiles: z.array(
    z.object({
      profile_id: z.number(),
      label: z.string(),
      share: z.number(),
      means: z.record(z.string(), z.number()),
    }),
  ),
  choices: z.array(
    z.object({ k: z.number(), bic: z.number(), min_share: z.number(), admissible: z.boolean() }),
  ),
});
export type ProfileModel = z.infer<typeof ProfileModelSchema>;

export const PsychometricReportSchema = z.object({
  version: z.string(),
  tenant_id: z.string(),
  generated_at: z.string(),
  mfrm: z.object({
    status: CalibrationStatusSchema,
    reason: z.string().nullable(),
    n_persons: z.number(),
    n_obs: z.number(),
    persons_per_scenario: z.record(z.string(), z.number()),
    linking_design: z.enum(['single_scenario', 'common_persons', 'equivalent_groups', 'none']),
    linking_persons: z.number(),
    thresholds: z.array(z.number()),
    sigma: z.number().nullable(),
    scenarios: z.array(FacetElementSchema),
    items: z.array(FacetElementSchema),
    raters: z.array(FacetElementSchema),
    person_reliability: z.number().nullable(),
    converged: z.boolean(),
  }),
  profiles: z.record(z.string(), ProfileModelSchema),
  // Sprint 18 (ADR-014); absent in reports stored before it.
  forms: z.record(z.string(), z.lazy(() => FormsReportSchema)).optional(),
});
export type PsychometricReport = z.infer<typeof PsychometricReportSchema>;

const FormsReportSchema = z.object({
  template_id: z.string(),
  parent_scenario_id: z.string().nullable(),
  margin: z.number(),
  forms: z.array(
    z.object({
      scenario_id: z.string(),
      domain_pack: z.string(),
      delta: z.number().nullable(),
      se: z.number().nullable(),
      diff_from_parent: z.number().nullable(),
      se_diff: z.number().nullable(),
      status: z.enum(['parallel', 'different', 'undetermined', 'not_calibrated']),
    }),
  ),
  model: z.object({
    status: z.enum(['fitted', 'insufficient_data']),
    reason: z.string().nullable(),
    n_variants: z.number(),
    reference_pack: z.string(),
    coefficients: z.array(
      z.object({
        name: z.string(),
        estimate: z.number(),
        se: z.number(),
        ci_low: z.number(),
        ci_high: z.number(),
      }),
    ),
    flagged_packs: z.array(z.string()),
  }),
});
export type FormsReport = z.infer<typeof FormsReportSchema>;

export async function getPsychometricCalibration(
  token: string,
  tenantId: string,
): Promise<PsychometricReport> {
  return apiFetch('/psychometrics/calibration', PsychometricReportSchema, token, tenantId);
}

/** A session on the calibrated scale, with its Shapley attribution (Sprints 16, 19). */
export const SessionMeasurementSchema = z.object({
  version: z.string(),
  session_id: z.string(),
  scenario_id: z.string(),
  calibrated_at: z.string().nullable().optional(),
  scale: z.object({
    status: z.enum(['measured', 'insufficient_evidence', 'not_calibrated']),
    reason: z.string().nullable().optional(),
    version: z.string().optional(),
    calibration_status: CalibrationStatusSchema.nullable().optional(),
    theta: z.number().nullable().optional(),
    psd: z.number().nullable().optional(),
    percentile: z.number().nullable().optional(),
    n_obs: z.number().default(0),
    uncalibrated_facets: z.array(z.string()).default([]),
    attribution_version: z.string().nullable().optional(),
    contributions: z
      .array(z.object({ dimension: z.string(), category: z.number(), logits: z.number() }))
      .default([]),
  }),
});
export type SessionMeasurement = z.infer<typeof SessionMeasurementSchema>;

export async function getSessionMeasurement(
  sessionId: string,
  token: string,
  tenantId: string,
): Promise<SessionMeasurement> {
  return apiFetch(
    `/sessions/${sessionId}/measurement`,
    SessionMeasurementSchema,
    token,
    tenantId,
  );
}

export async function runPsychometricCalibration(
  token: string,
  tenantId: string,
): Promise<PsychometricReport> {
  return apiFetch('/psychometrics/calibrate', PsychometricReportSchema, token, tenantId, {
    method: 'POST',
  });
}

// ─── Criterion validity (Sprint 17, ADR-013) ─────────────────────────────────

const UtilityInputsSchema = z.object({
  sd_y: z.number(),
  selection_ratio: z.number(),
  tenure_years: z.number(),
  n_hired: z.number(),
  cost_per_assessment: z.number(),
});

export const StudyConfigSchema = z.object({
  design: z.enum(['predictive', 'concurrent']),
  criterion_reliability: z.number().nullable(),
  min_months_since_hire: z.number(),
  utility: UtilityInputsSchema.nullable(),
});
export type StudyConfig = z.infer<typeof StudyConfigSchema>;

const ValidityCoefficientSchema = z.object({
  predictor: z.string(),
  criterion: z.string(),
  n: z.number(),
  status: z.enum(['insufficient_data', 'underpowered', 'reported']),
  r: z.number().nullable(),
  ci_low: z.number().nullable(),
  ci_high: z.number().nullable(),
  p_value: z.number().nullable(),
  p_holm: z.number().nullable(),
  r_operational: z.number().nullable(),
  operational_ci_low: z.number().nullable(),
  operational_ci_high: z.number().nullable(),
  range_restriction_u: z.number().nullable(),
  corrections: z.array(z.string()),
});
export type ValidityCoefficient = z.infer<typeof ValidityCoefficientSchema>;

export const ValidityReportSchema = z.object({
  version: z.string(),
  tenant_id: z.string(),
  generated_at: z.string(),
  design: z.enum(['predictive', 'concurrent']),
  criterion_reliability: z.number().nullable(),
  min_months_since_hire: z.number(),
  n_assessed: z.number(),
  n_with_criteria: z.number(),
  n_too_early: z.number(),
  n_unlinked: z.number(),
  composite_source: z.enum(['mfrm_theta', 'mean_z']),
  coefficients: z.array(ValidityCoefficientSchema),
  dimension_correlations: z.array(
    z.object({ a: z.string(), b: z.string(), n: z.number(), r: z.number().nullable() }),
  ),
  utility: z
    .object({
      predictor: z.string(),
      criterion: z.string(),
      validity: z.number(),
      z_selected: z.number(),
      n_assessed: z.number(),
      delta_u: z.number(),
      delta_u_low: z.number(),
      delta_u_high: z.number(),
      per_hire: z.number(),
    })
    .nullable(),
  notes: z.array(z.string()),
});
export type ValidityReport = z.infer<typeof ValidityReportSchema>;

export async function getValidityStudy(token: string, tenantId: string): Promise<StudyConfig> {
  return apiFetch('/validity/study', StudyConfigSchema, token, tenantId);
}

export async function putValidityStudy(
  token: string,
  tenantId: string,
  config: StudyConfig,
): Promise<StudyConfig> {
  return apiFetch('/validity/study', StudyConfigSchema, token, tenantId, {
    method: 'PUT',
    body: JSON.stringify(config),
  });
}

export async function getValidityReport(token: string, tenantId: string): Promise<ValidityReport> {
  return apiFetch('/validity/report', ValidityReportSchema, token, tenantId);
}

export async function runValidityStudy(token: string, tenantId: string): Promise<ValidityReport> {
  return apiFetch('/validity/analyze', ValidityReportSchema, token, tenantId, { method: 'POST' });
}

// ---------------------------------------------------------------------------
// Interview Companion guide (Sprint 20, F11, ADR-016)
// ---------------------------------------------------------------------------

export const GuideQuestionSchema = z.object({
  id: z.string(),
  kind: z.enum(['core', 'follow_up']),
  dimension: z.string(),
  ask: z.string(),
  follow_ups: z.array(z.string()).default([]),
  listen_for: z.array(z.string()).default([]),
  rationale: z.string().nullable().optional(),
  evidence_ids: z.array(z.string()).default([]),
  at_sec: z.number().nullable().optional(),
});
export type GuideQuestion = z.infer<typeof GuideQuestionSchema>;

export const InterviewGuideSchema = z.object({
  version: z.string(),
  session_id: z.string(),
  scenario_id: z.string(),
  generated_at: z.string(),
  evidence_version: z.string().nullable().optional(),
  core: z.array(GuideQuestionSchema),
  follow_ups: z.array(GuideQuestionSchema).default([]),
  notes: z.array(z.string()).default([]),
  markdown: z.string().default(''),
});
export type InterviewGuide = z.infer<typeof InterviewGuideSchema>;

export async function getInterviewGuide(
  sessionId: string,
  token: string,
  tenantId: string,
): Promise<InterviewGuide> {
  return apiFetch(
    `/sessions/${encodeURIComponent(sessionId)}/interview-guide`,
    InterviewGuideSchema,
    token,
    tenantId,
  );
}

// ─── Form assignment (Sprint 26/27, ADR-022) ─────────────────────────────────

export const FormCalibrationSchema = z.enum([
  'parent',
  'parallel',
  'undetermined',
  'not_calibrated',
  'different',
]);
export type FormCalibration = z.infer<typeof FormCalibrationSchema>;

export const AssignmentPoolSchema = z.enum(['operational', 'field_test']);
export type AssignmentPool = z.infer<typeof AssignmentPoolSchema>;

export const ExclusionReasonSchema = z.enum([
  'qa_not_passed',
  'no_ai_solo_baseline',
  'already_taken',
  'seen_domain_pack',
  'different_difficulty',
  'not_yet_parallel',
]);
export type ExclusionReason = z.infer<typeof ExclusionReasonSchema>;

/** Whether one form of a template can be assigned, and why not (mirrors FormEligibility). */
export const FormEligibilitySchema = z.object({
  scenario_id: z.string(),
  domain_pack: z.string(),
  calibration: FormCalibrationSchema,
  pool: AssignmentPoolSchema.nullable().optional(),
  reason: ExclusionReasonSchema.nullable().optional(),
});
export type FormEligibility = z.infer<typeof FormEligibilitySchema>;

export const TemplateSummarySchema = z.object({
  template_id: z.string(),
  parent_scenario_id: z.string(),
  n_forms: z.number(),
});
export type TemplateSummary = z.infer<typeof TemplateSummarySchema>;

export const TemplatePoolSchema = z.object({
  template_id: z.string(),
  field_test: z.boolean(),
  forms: z.array(FormEligibilitySchema),
});
export type TemplatePool = z.infer<typeof TemplatePoolSchema>;

export const AssignmentPolicySchema = z.object({
  version: z.string(),
  field_test_share: z.number(),
  balance_slack: z.number(),
  min_baseline_runs: z.number(),
  avoid_seen_packs: z.boolean(),
});

/** The audit record of one assignment. Global exposure counts are never returned. */
export const AssignmentRecordSchema = z.object({
  assignment_id: z.string(),
  version: z.string(),
  template_id: z.string(),
  candidate_id: z.string(),
  attempt: z.number(),
  field_test: z.boolean(),
  policy: AssignmentPolicySchema,
  seed: z.string(),
  pool: AssignmentPoolSchema,
  eligibility: z.array(FormEligibilitySchema),
  band: z.array(z.string()),
  scenario_id: z.string(),
  calibration: FormCalibrationSchema,
});
export type AssignmentRecord = z.infer<typeof AssignmentRecordSchema>;

export async function getAssignmentTemplates(
  token: string,
  tenantId: string,
): Promise<TemplateSummary[]> {
  return apiFetch('/assignment/templates', z.array(TemplateSummarySchema), token, tenantId);
}

export async function getTemplatePool(
  templateId: string,
  options: { candidateId?: string; fieldTest?: boolean },
  token: string,
  tenantId: string,
): Promise<TemplatePool> {
  const q = new URLSearchParams();
  if (options.candidateId) q.set('candidate_id', options.candidateId);
  if (options.fieldTest) q.set('field_test', 'true');
  const qs = q.toString();
  return apiFetch(
    `/assignment/templates/${encodeURIComponent(templateId)}/pool${qs ? `?${qs}` : ''}`,
    TemplatePoolSchema,
    token,
    tenantId,
  );
}

/** The session's assignment record, or null when the session was started by scenario id. */
export async function getSessionAssignment(
  sessionId: string,
  token: string,
  tenantId: string,
): Promise<AssignmentRecord | null> {
  try {
    return await apiFetch(
      `/sessions/${encodeURIComponent(sessionId)}/assignment`,
      AssignmentRecordSchema,
      token,
      tenantId,
    );
  } catch (e) {
    if (e instanceof Error && e.message.startsWith('API 404')) return null;
    throw e;
  }
}
