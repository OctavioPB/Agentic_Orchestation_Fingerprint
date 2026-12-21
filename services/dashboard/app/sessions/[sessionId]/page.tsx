'use client';
// Fingerprint detail requires client-side token access

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { decodeTenantId, getTokenFromCookie } from '@/lib/auth';
import type { AssignmentRecord, DimensionResult, Fingerprint, SessionMeasurement } from '@/services/api';
import { getFingerprint, getSessionAssignment, getSessionMeasurement } from '@/services/api';
import {
  INSUFFICIENT_LABEL,
  SCORE_KEYS,
  detailOf,
  intervalLabel,
  isLegacy,
  judgeNote,
  efficiencyNote,
  chaosChecklist,
  pct,
  provenanceLine,
  trustProfile,
} from '@/lib/scores';
import TrustQuadrant from '@/components/charts/TrustQuadrant';
import StrategyMap from '@/components/charts/StrategyMap';
import Eyebrow from '@/components/ui/Eyebrow';
import StyleClusterBadge from '@/components/ui/StyleClusterBadge';
import EfficiencyRatioGauge from '@/components/charts/EfficiencyRatioGauge';
import ScoreRadar from '@/components/charts/ScoreRadar';
import ReasoningTrace from '@/components/charts/ReasoningTrace';
import InteractionGraph from '@/components/charts/InteractionGraph';
import MeasureAttribution from '@/components/charts/MeasureAttribution';
import GroundedReport from '@/components/report/GroundedReport';
import AssignmentRecordCard from '@/components/assignment/AssignmentRecordCard';

const SCORE_LABELS: Record<string, string> = {
  efficiency_ratio: 'Efficiency Ratio',
  trust_calibration: 'Trust Calibration',
  correction_velocity: 'Correction Velocity',
  decomposition_score: 'Decomposition',
  chaos_resilience: 'Chaos Resilience',
  verification: 'Verification',
};

function ScoreKpi({
  label,
  value,
  detail,
}: {
  label: string;
  value: number | null;
  detail?: DimensionResult;
}) {
  const missing = value == null;
  const ci = intervalLabel(detail);
  const legacy = isLegacy(detail);
  const judge = judgeNote(detail);
  return (
    <div
      style={{
        backgroundColor: '#fff',
        borderRadius: 12,
        boxShadow: '0 1px 4px rgba(0,51,102,0.08)',
        display: 'flex',
        alignItems: 'stretch',
        overflow: 'hidden',
      }}
    >
      {/* Left accent bar — BRAND KPI card */}
      <div style={{ width: 3, background: 'var(--gold)', flexShrink: 0 }} />
      <div style={{ padding: '18px 20px', flex: 1 }}>
        <div
          style={{
            fontFamily: "'Fraunces', Georgia, serif",
            fontSize: 28,
            fontWeight: 300,
            color: missing ? 'var(--primary-30)' : 'var(--dark)',
            lineHeight: 1,
          }}
          title={missing ? (detail?.reason ?? INSUFFICIENT_LABEL) : undefined}
        >
          {pct(value)}
        </div>
        {(missing || ci) && (
          <div
            style={{ fontFamily: 'var(--fb)', fontSize: 10, color: 'var(--mid)', marginTop: 6 }}
            title={missing ? (detail?.reason ?? undefined) : 'Bootstrap 90% interval'}
          >
            {missing ? INSUFFICIENT_LABEL : ci}
          </div>
        )}
        <div
          style={{
            fontFamily: 'var(--fb)',
            fontSize: 10,
            letterSpacing: '2px',
            textTransform: 'uppercase',
            color: 'var(--mid)',
            marginTop: 6,
          }}
        >
          {label}
        </div>
        {legacy && (
          <div
            style={{ fontFamily: 'var(--fb)', fontSize: 9, color: 'var(--gold)', marginTop: 4, letterSpacing: '1px' }}
            title={String(detail?.details.caveat ?? 'Scored without fault labels (scenario v1).')}
          >
            LEGACY METHOD
          </div>
        )}
        {judge && (
          <div
            style={{
              fontFamily: 'var(--fb)',
              fontSize: 9,
              color: judge.warn ? '#E03448' : 'var(--mid)',
              marginTop: 4,
              letterSpacing: '0.5px',
            }}
            title={judge.tooltip}
          >
            {judge.text}
          </div>
        )}
      </div>
    </div>
  );
}

export default function FingerprintPage() {
  const params = useParams<{ sessionId: string }>();
  const [fp, setFp] = useState<Fingerprint | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [measurement, setMeasurement] = useState<SessionMeasurement | null>(null);
  const [assignment, setAssignment] = useState<AssignmentRecord | null>(null);

  useEffect(() => {
    const token = getTokenFromCookie();
    const tenantId = token ? decodeTenantId(token) : null;
    if (!token || !tenantId || !params.sessionId) {
      setError('Not authenticated or invalid session ID.');
      setLoading(false);
      return;
    }
    getFingerprint(params.sessionId, token, tenantId)
      .then(setFp)
      .catch((err: unknown) =>
        setError(err instanceof Error ? err.message : 'Fingerprint not yet assembled.'),
      )
      .finally(() => setLoading(false));
    // Optional: the calibrated measure only exists once the tenant has run a calibration.
    getSessionMeasurement(params.sessionId, token, tenantId)
      .then(setMeasurement)
      .catch(() => setMeasurement(null));
    // Optional: only sessions started from a template have an assignment record.
    getSessionAssignment(params.sessionId, token, tenantId)
      .then(setAssignment)
      .catch(() => setAssignment(null));
  }, [params.sessionId]);

  if (loading) {
    return (
      <div style={{ padding: '80px 48px', textAlign: 'center' }}>
        <p style={{ fontFamily: 'var(--fb)', fontSize: 14, color: 'var(--mid)' }}>
          Loading fingerprint…
        </p>
      </div>
    );
  }

  if (error || !fp) {
    return (
      <div
        style={{
          maxWidth: 600,
          margin: '80px auto',
          padding: '40px',
          background: '#fff',
          borderRadius: 14,
          borderLeft: '3px solid var(--gold)',
          boxShadow: '0 1px 6px rgba(0,51,102,0.09)',
        }}
      >
        <h2
          style={{
            fontFamily: "'Fraunces', Georgia, serif",
            fontSize: 20,
            fontWeight: 400,
            color: '#0a1628',
            marginBottom: 8,
          }}
        >
          Fingerprint pending
        </h2>
        <p style={{ fontFamily: 'var(--fb)', fontSize: 14, color: 'var(--mid)' }}>
          {error ?? 'This fingerprint has not been assembled yet. Check back after the Airflow DAG completes.'}
        </p>
      </div>
    );
  }

  const benchmarkLevel =
    fp.benchmark_delta != null ? Math.max(0, 1 - fp.benchmark_delta) : undefined;
  const profile = trustProfile(fp);

  return (
    <>
      {/* Hero */}
      <section
        data-print-hero
        data-print-color
        style={{
          background: 'var(--primary)',
          backgroundImage: `
            linear-gradient(rgba(255,255,255,.025) 1px, transparent 1px),
            linear-gradient(90deg, rgba(255,255,255,.025) 1px, transparent 1px)`,
          backgroundSize: '48px 48px',
          padding: '56px 48px',
        }}
      >
        <div style={{ maxWidth: 1200, margin: '0 auto', display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 24 }}>
          <div>
            <h1
              style={{
                fontFamily: "'Fraunces', Georgia, serif",
                fontSize: 32,
                fontWeight: 400,
                color: '#fff',
                lineHeight: 1.2,
                marginBottom: 8,
              }}
            >
              Orchestration{' '}
              <em style={{ fontStyle: 'italic', color: 'var(--gold-light)' }}>fingerprint</em>
            </h1>
            <p style={{ fontFamily: 'var(--fb)', fontSize: 14, color: 'rgba(255,255,255,0.6)' }}>
              Scenario: {fp.scenario_id} · Session: {fp.session_id.slice(0, 8)}…
            </p>
            {provenanceLine(fp) && (
              <p
                style={{
                  fontFamily: 'var(--fb)',
                  fontSize: 11,
                  color: 'rgba(255,255,255,0.45)',
                  marginTop: 4,
                }}
                title="Two sessions are comparable number for number only when these versions match."
              >
                {provenanceLine(fp)}
              </p>
            )}
            <div style={{ marginTop: 16 }}>
              <StyleClusterBadge cluster={fp.style_cluster ?? null} />
            </div>
          </div>

          {/* Candidate development report (F7, Sprint 15) — hidden when printing */}
          <Link
            data-no-print
            href={`/sessions/${fp.session_id}/candidate-report`}
            style={{
              flexShrink: 0,
              alignSelf: 'center',
              padding: '10px 20px',
              border: '1.5px solid rgba(255,255,255,0.4)',
              borderRadius: 8,
              color: '#fff',
              fontFamily: 'var(--fb)',
              fontSize: 11,
              fontWeight: 600,
              letterSpacing: '2px',
              textTransform: 'uppercase',
              textDecoration: 'none',
            }}
          >
            Candidate report
          </Link>

          {/* Interview Companion guide (F11, Sprint 20) — hidden when printing */}
          <Link
            data-no-print
            href={`/sessions/${fp.session_id}/interview-guide`}
            style={{
              flexShrink: 0,
              alignSelf: 'center',
              padding: '10px 20px',
              border: '1.5px solid rgba(255,255,255,0.4)',
              borderRadius: 8,
              color: '#fff',
              fontFamily: 'var(--fb)',
              fontSize: 11,
              fontWeight: 600,
              letterSpacing: '2px',
              textTransform: 'uppercase',
              textDecoration: 'none',
            }}
          >
            Interview guide
          </Link>

          {/* Export button — hidden when printing */}
          <button
            data-no-print
            onClick={() => window.print()}
            style={{
              flexShrink: 0,
              alignSelf: 'center',
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              padding: '10px 20px',
              background: 'transparent',
              border: '1.5px solid rgba(255,255,255,0.4)',
              borderRadius: 8,
              color: '#fff',
              fontFamily: 'var(--fb)',
              fontSize: 11,
              fontWeight: 600,
              letterSpacing: '2px',
              textTransform: 'uppercase',
              cursor: 'pointer',
              transition: 'border-color 0.15s, background 0.15s',
            }}
            onMouseEnter={e => {
              (e.currentTarget as HTMLButtonElement).style.borderColor = 'var(--gold)';
              (e.currentTarget as HTMLButtonElement).style.background = 'rgba(200,152,42,0.12)';
            }}
            onMouseLeave={e => {
              (e.currentTarget as HTMLButtonElement).style.borderColor = 'rgba(255,255,255,0.4)';
              (e.currentTarget as HTMLButtonElement).style.background = 'transparent';
            }}
          >
            <svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true">
              <path d="M7 1v8M4 6l3 3 3-3" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round"/>
              <path d="M2 10v1.5A1.5 1.5 0 003.5 13h7A1.5 1.5 0 0012 11.5V10" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round"/>
            </svg>
            Export PDF
          </button>
        </div>
      </section>

      {/* KPI row */}
      <section style={{ maxWidth: 1200, margin: '0 auto', padding: '40px 48px 0' }}>
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))',
            gap: 16,
          }}
        >
          {SCORE_KEYS.map((key) => (
            <ScoreKpi
              key={key}
              label={SCORE_LABELS[key] ?? key}
              value={fp.scores[key]}
              detail={detailOf(fp, key)}
            />
          ))}
        </div>
      </section>

      {/* Calibrated measure and where it comes from (Sprint 19, ADR-015) */}
      {measurement && (
        <section style={{ maxWidth: 1200, margin: '0 auto', padding: '24px 48px 0' }}>
          <div
            style={{
              background: '#fff',
              borderRadius: 12,
              padding: '28px',
              boxShadow: '0 1px 6px rgba(0,51,102,0.09)',
            }}
          >
            <Eyebrow>Calibrated measure</Eyebrow>
            <h3
              style={{
                fontFamily: 'var(--fb)',
                fontSize: 16,
                fontWeight: 600,
                color: '#0a1628',
                marginBottom: 14,
              }}
            >
              What drives this session&apos;s measure
            </h3>
            <MeasureAttribution measurement={measurement} />
          </div>
        </section>
      )}

      {/* How the form was chosen (Sprint 27, ADR-022) */}
      {assignment && (
        <section style={{ maxWidth: 1200, margin: '0 auto', padding: '24px 48px 0' }}>
          <AssignmentRecordCard record={assignment} />
        </section>
      )}

      {/* Charts */}
      <section style={{ maxWidth: 1200, margin: '0 auto', padding: '40px 48px' }}>

        {/* Row 1: ScoreRadar + EfficiencyGauge */}
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 24, marginBottom: 24 }}>
          <div
            style={{
              background: '#fff',
              borderRadius: 12,
              padding: '28px',
              boxShadow: '0 1px 6px rgba(0,51,102,0.09)',
            }}
          >
            <Eyebrow>Score radar</Eyebrow>
            <h3
              style={{
                fontFamily: 'var(--fb)',
                fontSize: 16,
                fontWeight: 600,
                color: '#0a1628',
                marginBottom: 20,
              }}
            >
              {SCORE_KEYS.length}-Dimension Profile
            </h3>
            <ScoreRadar scores={fp.scores} benchmarkLevel={benchmarkLevel} />
            <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)', lineHeight: 1.6, marginTop: 16 }}>
              Six orchestration dimensions scored 0–100. The dashed polygon marks the senior-engineer benchmark; a larger candidate shape signals stronger leadership. Axes marked n/a had insufficient evidence in this session and are not scored.
            </p>
          </div>

          <div
            style={{
              background: '#fff',
              borderRadius: 12,
              padding: '28px',
              boxShadow: '0 1px 6px rgba(0,51,102,0.09)',
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'center',
            }}
          >
            <Eyebrow>Efficiency</Eyebrow>
            <h3
              style={{
                fontFamily: 'var(--fb)',
                fontSize: 16,
                fontWeight: 600,
                color: '#0a1628',
                marginBottom: 20,
              }}
            >
              vs AI-solo Baseline
            </h3>
            <EfficiencyRatioGauge
              score={fp.scores.efficiency_ratio}
              reason={detailOf(fp, 'efficiency_ratio')?.reason}
            />
            <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)', lineHeight: 1.6, marginTop: 16, textAlign: 'center' }}>
              {efficiencyNote(fp)}
            </p>
          </div>
        </div>

        {/* Trust profile — only for sessions scored with fault labels (scenario v2+) */}
        {profile && (
          <div
            style={{
              background: '#fff',
              borderRadius: 12,
              padding: '28px',
              boxShadow: '0 1px 6px rgba(0,51,102,0.09)',
              marginBottom: 24,
              display: 'grid',
              gridTemplateColumns: '1.2fr 1fr',
              gap: 32,
              alignItems: 'center',
            }}
          >
            <TrustQuadrant profile={profile} />
            <div>
              <Eyebrow>Trust profile</Eyebrow>
              <h3
                style={{
                  fontFamily: 'var(--fb)',
                  fontSize: 16,
                  fontWeight: 600,
                  color: '#0a1628',
                  marginBottom: 12,
                }}
              >
                Does the candidate catch real agent errors?
              </h3>
              <p style={{ fontFamily: 'var(--fb)', fontSize: 13, color: '#374151', lineHeight: 1.7 }}>
                During the session the sub-agents delivered scripted, known errors. Discernment
                measures how well the candidate separated those errors from correct output.
                The horizontal position shows the tendency: correcting too little (over-trusting)
                or questioning correct output (over-skeptical).
              </p>
              <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)', lineHeight: 1.6, marginTop: 12 }}>
                Discernment {pct(profile.auc)}
                {intervalLabel(detailOf(fp, 'trust_calibration'))
                  ? ` (${intervalLabel(detailOf(fp, 'trust_calibration'))})`
                  : ''}
                . With few injected errors per session, read the position as indicative, and use
                it to guide follow-up interview questions rather than as a verdict.
              </p>
            </div>
          </div>
        )}

        {/* Strategy map (F8) — scoring 3.0.0+ sessions with candidate actions */}
        {fp.strategy_map && (
          <div
            style={{
              background: '#fff',
              borderRadius: 12,
              padding: '28px',
              boxShadow: '0 1px 6px rgba(0,51,102,0.09)',
              marginBottom: 24,
            }}
          >
            <Eyebrow>Strategy map</Eyebrow>
            <h3
              style={{
                fontFamily: 'var(--fb)',
                fontSize: 16,
                fontWeight: 600,
                color: '#0a1628',
                marginBottom: 16,
              }}
            >
              How the candidate worked the incident
            </h3>
            <StrategyMap map={fp.strategy_map} checklist={chaosChecklist(fp)} />
          </div>
        )}

        {/* Row 2: InteractionGraph (left) + ReasoningTrace / Assessment stacked (right) */}
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 24 }}>
          {/* InteractionGraph */}
          <div
            style={{
              background: '#fff',
              borderRadius: 12,
              padding: '28px',
              boxShadow: '0 1px 6px rgba(0,51,102,0.09)',
            }}
          >
            <Eyebrow>Interaction graph</Eyebrow>
            <h3
              style={{
                fontFamily: 'var(--fb)',
                fontSize: 16,
                fontWeight: 600,
                color: '#0a1628',
                marginBottom: 20,
              }}
            >
              Candidate–Agent Network
            </h3>
            <InteractionGraph graph={fp.interaction_graph} />
            <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)', lineHeight: 1.6, marginTop: 16 }}>
              Nodes are the candidate and three sub-agents. Edge weight reflects message volume; correction counts show how often the candidate overrode an agent response.
            </p>
          </div>

          {/* ReasoningTrace + Assessment Report — stacked in the right column */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 24 }}>
            <div
              style={{
                background: '#fff',
                borderRadius: 12,
                padding: '28px',
                boxShadow: '0 1px 6px rgba(0,51,102,0.09)',
              }}
            >
              <Eyebrow>Reasoning trace</Eyebrow>
              <h3
                style={{
                  fontFamily: 'var(--fb)',
                  fontSize: 16,
                  fontWeight: 600,
                  color: '#0a1628',
                  marginBottom: 20,
                }}
              >
                Reconstructed Thought Tree
              </h3>
              <ReasoningTrace trace={fp.reasoning_trace} />
              <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)', lineHeight: 1.6, marginTop: 16 }}>
                Key decision moments reconstructed by the Shadow Agent from prompt and correction events, ordered chronologically through the session.
              </p>
            </div>

            {fp.report_markdown && (
              <div
                style={{
                  background: '#fff',
                  borderRadius: 12,
                  padding: '28px',
                  boxShadow: '0 1px 6px rgba(0,51,102,0.09)',
                  borderLeft: '3px solid var(--gold)',
                  flex: 1,
                }}
              >
                <Eyebrow>Assessment report</Eyebrow>
                <h3
                  style={{
                    fontFamily: 'var(--fb)',
                    fontSize: 16,
                    fontWeight: 600,
                    color: '#0a1628',
                    marginBottom: 20,
                  }}
                >
                  Leadership Narrative
                </h3>
                <GroundedReport markdown={fp.report_markdown} grounding={fp.report_grounding} />
              </div>
            )}
          </div>
        </div>
      </section>
    </>
  );
}
