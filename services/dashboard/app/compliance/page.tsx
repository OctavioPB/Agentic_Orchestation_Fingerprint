'use client';

/**
 * Compliance Pack (Sprint 15, F4, ADR-010).
 *
 * Per scenario version: the bias-audit data package (NYC LL144 scoring-rate impact ratios
 * from the latest fairness report), the scoring model card, the EU AI Act Annex IV outline
 * and the candidate notice template. orchid supplies the data; an independent auditor and
 * counsel do the audit and the legal review — the page says so above everything else.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { decodeTenantId, getTokenFromCookie } from '@/lib/auth';
import { getCompliancePack, runFairnessReport } from '@/services/api';
import type { CompliancePack, ImpactRow } from '@/services/api';
import Eyebrow from '@/components/ui/Eyebrow';

const SCENARIOS = ['scenario_corrupted_warehouse_v2', 'scenario_silent_pipeline_v2'];
const AXES = ['sex', 'race_ethnicity', 'intersectional'] as const;

const card: React.CSSProperties = {
  background: 'var(--white)',
  border: '1px solid var(--primary-10)',
  borderRadius: 12,
  padding: 24,
  marginBottom: 20,
};

const h2: React.CSSProperties = {
  fontFamily: 'var(--fd)',
  fontSize: 22,
  color: 'var(--primary)',
  margin: '0 0 12px',
};

const small: React.CSSProperties = { fontFamily: 'var(--fb)', fontSize: 13, color: 'var(--mid)' };

const th: React.CSSProperties = {
  fontFamily: 'var(--fb)',
  fontSize: 10,
  letterSpacing: '1.5px',
  textTransform: 'uppercase',
  color: 'var(--mid)',
  textAlign: 'left',
  padding: '6px 8px',
  borderBottom: '1px solid var(--primary-10)',
};

const td: React.CSSProperties = {
  fontFamily: 'var(--fb)',
  fontSize: 13,
  padding: '6px 8px',
  borderBottom: '1px solid var(--primary-10)',
};

const button: React.CSSProperties = {
  fontFamily: 'var(--fb)',
  fontSize: 13,
  fontWeight: 600,
  background: 'var(--primary)',
  color: '#fff',
  border: 'none',
  borderRadius: 8,
  padding: '8px 16px',
  cursor: 'pointer',
};

const STATUS_LABEL: Record<string, { text: string; color: string }> = {
  filled: { text: 'Filled by orchid', color: '#0D5C3A' },
  provider_input: { text: 'orchid to complete', color: '#7A4F00' },
  deployer_input: { text: 'Employer to complete', color: '#336699' },
};

function ratioNote(r: ImpactRow): { text: string; color: string } {
  if (r.excluded_small) return { text: 'Excluded (<2%)', color: 'var(--mid)' };
  if (r.below_four_fifths)
    return { text: r.unstable ? 'Below 4/5 · unstable' : 'Below 4/5', color: '#7A1E1E' };
  if (r.unstable) return { text: 'Unstable', color: '#7A4F00' };
  return { text: '', color: 'var(--mid)' };
}

function download(name: string, text: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/markdown' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

export default function CompliancePage() {
  const [scenario, setScenario] = useState(SCENARIOS[0]);
  const [pack, setPack] = useState<CompliancePack | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [dimension, setDimension] = useState('trust_calibration');

  const auth = useMemo(() => {
    const token = getTokenFromCookie();
    const tenant = token ? decodeTenantId(token) : null;
    return token && tenant ? { token, tenant } : null;
  }, []);

  const load = useCallback(async () => {
    if (!auth) return;
    setError(null);
    try {
      setPack(await getCompliancePack(scenario, auth.token, auth.tenant));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, [auth, scenario]);

  useEffect(() => {
    void load();
  }, [load]);

  const runFairness = async () => {
    if (!auth) return;
    setBusy(true);
    setError(null);
    try {
      await runFairnessReport(scenario, auth.token, auth.tenant);
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (!auth) {
    return <div style={{ padding: 40, ...small }}>Sign in to view the Compliance Pack.</div>;
  }

  const audit = pack?.bias_audit;
  const rows = audit?.rows.filter((r) => r.dimension === dimension) ?? [];

  return (
    <div style={{ maxWidth: 1100, margin: '0 auto', padding: '32px 16px' }}>
      <Eyebrow>Compliance</Eyebrow>
      <h1 style={{ fontFamily: 'var(--fd)', fontSize: 34, color: 'var(--primary)', margin: '8px 0 16px' }}>
        Compliance Pack
      </h1>

      <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'center', marginBottom: 20 }}>
        <select
          value={scenario}
          onChange={(e) => setScenario(e.target.value)}
          style={{ ...td, border: '1px solid var(--primary-30)', borderRadius: 8 }}
          aria-label="Scenario version"
        >
          {SCENARIOS.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        <button style={button} onClick={runFairness} disabled={busy}>
          {busy ? 'Computing…' : 'Recompute fairness report'}
        </button>
        {pack && (
          <button
            style={{ ...button, background: 'var(--white)', color: 'var(--primary)', border: '1px solid var(--primary-30)' }}
            onClick={() => download(`orchid-compliance-${scenario}.md`, pack.markdown)}
          >
            Download Markdown
          </button>
        )}
      </div>

      {error && <div style={{ ...card, color: '#7A1E1E', ...small }}>{error}</div>}

      {pack && (
        <>
          <div style={{ ...card, borderLeft: '4px solid var(--gold)', background: '#FFFBF0' }}>
            <p style={{ ...small, color: 'var(--primary)', margin: 0 }}>{pack.disclaimer}</p>
          </div>

          <section style={card}>
            <h2 style={h2}>1. Bias audit data package (NYC LL144)</h2>
            {audit?.status === 'no_report' ? (
              <p style={small}>No fairness report yet. Recompute it to fill this section.</p>
            ) : (
              audit && (
                <>
                  <p style={small}>
                    {audit.n_candidates} candidates · {audit.n_self_identified} self-identified ·{' '}
                    {audit.fairness_version}
                    {audit.exploratory && (
                      <strong style={{ color: '#7A4F00' }}> · exploratory sample (&lt;200)</strong>
                    )}
                  </p>
                  <p style={small}>
                    Scoring rate = share of a category above the full-sample median. Impact ratio =
                    scoring rate ÷ highest scoring rate. Unknown (excluded):{' '}
                    {audit.unknown_by_dimension[dimension] ?? 0}. Only sessions scored under the
                    current major scoring version are counted, so a formula change never reads as a
                    group difference.
                  </p>
                  <select
                    value={dimension}
                    onChange={(e) => setDimension(e.target.value)}
                    style={{ ...td, border: '1px solid var(--primary-30)', borderRadius: 8, margin: '8px 0' }}
                    aria-label="Dimension"
                  >
                    {Object.keys(pack.model_card.dimensions).map((d) => (
                      <option key={d} value={d}>
                        {d}
                      </option>
                    ))}
                  </select>
                  {AXES.map((axis) => {
                    const axisRows = rows.filter((r) => r.axis === axis);
                    if (axisRows.length === 0) return null;
                    return (
                      <div key={axis} style={{ overflowX: 'auto', marginTop: 12 }}>
                        <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                          <thead>
                            <tr>
                              <th style={th}>{axis.replace('_', ' / ')}</th>
                              <th style={th}>n</th>
                              <th style={th}>Scoring rate</th>
                              <th style={th}>Impact ratio</th>
                              <th style={th}>Note</th>
                            </tr>
                          </thead>
                          <tbody>
                            {axisRows.map((r) => {
                              const note = ratioNote(r);
                              return (
                                <tr key={r.category}>
                                  <td style={td}>{r.category}</td>
                                  <td style={td}>{r.n}</td>
                                  <td style={td}>{r.scoring_rate.toFixed(2)}</td>
                                  <td style={td}>{r.impact_ratio === null ? '—' : r.impact_ratio.toFixed(2)}</td>
                                  <td style={{ ...td, color: note.color, fontWeight: 600 }}>{note.text}</td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    );
                  })}
                  {audit.flags.length > 0 && (
                    <div style={{ marginTop: 16 }}>
                      <strong style={{ ...small, color: 'var(--primary)' }}>Flags for the auditor</strong>
                      <ul style={small}>
                        {audit.flags.map((f) => (
                          <li key={f}>{f}</li>
                        ))}
                      </ul>
                    </div>
                  )}
                </>
              )
            )}
          </section>

          <section style={card}>
            <h2 style={h2}>2. Scoring model card</h2>
            <p style={small}>
              Scoring {pack.model_card.scoring_version} · scenario {pack.model_card.scenario_version} ·
              faults {pack.model_card.fault_script_version ?? '—'} · checks{' '}
              {pack.model_card.outcome_checks_version ?? '—'} · Shadow {pack.model_card.shadow_model_id} (
              {pack.model_card.shadow_rubric_version}) · AI-solo runs {pack.model_card.ai_solo_baseline_runs}
            </p>
            <div style={{ overflowX: 'auto' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                <thead>
                  <tr>
                    <th style={th}>Dimension</th>
                    <th style={th}>Measures</th>
                    <th style={th}>Method</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(pack.model_card.dimensions).map(([k, v]) => (
                    <tr key={k}>
                      <td style={{ ...td, fontWeight: 600 }}>{k}</td>
                      <td style={td}>{v.construct}</td>
                      <td style={{ ...td, color: 'var(--mid)' }}>{v.method}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(280px, 1fr))', gap: 20, marginTop: 16 }}>
              <div>
                <strong style={{ ...small, color: 'var(--primary)' }}>orchid does not</strong>
                <ul style={small}>
                  {pack.model_card.does_not.map((x) => (
                    <li key={x}>{x}</li>
                  ))}
                </ul>
              </div>
              <div>
                <strong style={{ ...small, color: 'var(--primary)' }}>Known limitations</strong>
                <ul style={small}>
                  {pack.model_card.limitations.map((x) => (
                    <li key={x}>{x}</li>
                  ))}
                </ul>
              </div>
            </div>
          </section>

          <section style={card}>
            <h2 style={h2}>3. EU AI Act technical documentation (Annex IV outline)</h2>
            {pack.annex_iv.map((s) => (
              <div key={s.heading} style={{ padding: '10px 0', borderBottom: '1px solid var(--primary-10)' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
                  <strong style={{ fontFamily: 'var(--fb)', fontSize: 14, color: 'var(--primary)' }}>{s.heading}</strong>
                  <span style={{ ...small, color: STATUS_LABEL[s.status].color, fontWeight: 600 }}>
                    {STATUS_LABEL[s.status].text}
                  </span>
                </div>
                <p style={{ ...small, margin: '6px 0 0' }}>{s.content}</p>
              </div>
            ))}
          </section>

          <section style={card}>
            <h2 style={h2}>4. Candidate notice template</h2>
            <pre style={{ ...small, whiteSpace: 'pre-wrap', background: 'var(--light)', padding: 16, borderRadius: 8 }}>
              {pack.candidate_notice_markdown}
            </pre>
          </section>
        </>
      )}
    </div>
  );
}
