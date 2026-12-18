'use client';

/**
 * Validity (Sprint 17, ADR-013).
 *
 * The tenant's criterion-related validity study: do orchid scores, taken before hire, go
 * with post-hire performance? Client component because it reads the auth cookie and edits
 * the study design. Aggregates only; criterion data is uploaded through the API (HRIS
 * integration) and never shown per candidate.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { decodeTenantId, getTokenFromCookie } from '@/lib/auth';
import {
  getValidityReport,
  getValidityStudy,
  putValidityStudy,
  runValidityStudy,
} from '@/services/api';
import type { StudyConfig, ValidityCoefficient, ValidityReport } from '@/services/api';
import Eyebrow from '@/components/ui/Eyebrow';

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
  fontVariantNumeric: 'tabular-nums',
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
const input: React.CSSProperties = {
  fontFamily: 'var(--fb)',
  fontSize: 13,
  padding: '6px 8px',
  border: '1px solid var(--primary-30)',
  borderRadius: 6,
  width: 120,
};
const label: React.CSSProperties = { ...small, display: 'flex', flexDirection: 'column', gap: 4 };

const CRITERIA: Record<string, string> = {
  performance_rating: 'Manager performance rating',
  ramp_achieved: 'Reached ramp target',
  retained_12m: 'Retained at 12 months',
  quality_of_hire: 'Quality of hire (composite)',
};

const STATUS: Record<string, { text: string; color: string }> = {
  reported: { text: 'Reported', color: '#0D5C3A' },
  underpowered: { text: 'Underpowered (<85)', color: '#7A4F00' },
  insufficient_data: { text: 'Withheld (<30)', color: '#7A1E1E' },
};

const DEFAULT_UTILITY = {
  sd_y: 60000,
  selection_ratio: 0.5,
  tenure_years: 2.5,
  n_hired: 10,
  cost_per_assessment: 40,
};

const f2 = (x: number | null) => (x === null ? '—' : x.toFixed(2));
const money = (x: number) =>
  x.toLocaleString(undefined, { style: 'currency', currency: 'USD', maximumFractionDigits: 0 });
const pretty = (s: string) => (s === 'composite' ? 'Composite' : s.replace(/_/g, ' '));

function CoefficientTable({ rows }: { rows: ValidityCoefficient[] }) {
  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={{ borderCollapse: 'collapse', width: '100%' }}>
        <thead>
          <tr>
            {['Predictor', 'n', 'r', '95% CI', 'Holm p', 'Operational r', '95% CI', ''].map((h, i) => (
              <th key={`${h}-${i}`} style={th}>
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((c) => {
            const s = STATUS[c.status];
            const composite = c.predictor === 'composite';
            return (
              <tr key={c.predictor} style={composite ? { background: 'var(--primary-10)' } : undefined}>
                <td style={{ ...td, fontWeight: composite ? 600 : 400 }}>{pretty(c.predictor)}</td>
                <td style={td}>{c.n}</td>
                <td style={td}>{f2(c.r)}</td>
                <td style={td}>{c.ci_low === null ? '—' : `${f2(c.ci_low)} – ${f2(c.ci_high)}`}</td>
                <td style={td}>{c.p_holm === null ? '—' : c.p_holm < 0.001 ? '<.001' : c.p_holm.toFixed(3)}</td>
                <td style={{ ...td, color: 'var(--primary)', fontWeight: 600 }} title={c.corrections.join('; ')}>
                  {f2(c.r_operational)}
                </td>
                <td style={td}>
                  {c.operational_ci_low === null ? '—' : `${f2(c.operational_ci_low)} – ${f2(c.operational_ci_high)}`}
                </td>
                <td style={{ ...td, color: s.color, fontSize: 12 }}>{s.text}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function StudyForm({
  config,
  onSave,
  busy,
}: {
  config: StudyConfig;
  onSave: (c: StudyConfig) => void;
  busy: boolean;
}) {
  const [draft, setDraft] = useState<StudyConfig>(config);
  useEffect(() => setDraft(config), [config]);
  const u = draft.utility;
  const setU = (k: keyof typeof DEFAULT_UTILITY, v: string) =>
    setDraft({ ...draft, utility: { ...(u ?? DEFAULT_UTILITY), [k]: Number(v) } });

  return (
    <section style={card}>
      <h2 style={h2}>Study design</h2>
      <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap', alignItems: 'flex-end', marginBottom: 12 }}>
        <label style={label}>
          Design
          <select
            style={{ ...input, width: 160 }}
            value={draft.design}
            onChange={(e) => setDraft({ ...draft, design: e.target.value as StudyConfig['design'] })}
          >
            <option value="predictive">Predictive (applicants)</option>
            <option value="concurrent">Concurrent (employees)</option>
          </select>
        </label>
        <label style={label}>
          Rating reliability
          <input
            style={input}
            type="number"
            step="0.01"
            min="0.01"
            max="1"
            value={draft.criterion_reliability ?? ''}
            placeholder="none"
            onChange={(e) =>
              setDraft({ ...draft, criterion_reliability: e.target.value === '' ? null : Number(e.target.value) })
            }
          />
        </label>
        <label style={label}>
          Min. months after hire
          <input
            style={input}
            type="number"
            min="0"
            value={draft.min_months_since_hire}
            onChange={(e) => setDraft({ ...draft, min_months_since_hire: Number(e.target.value) })}
          />
        </label>
        <label style={{ ...small, display: 'flex', gap: 6, alignItems: 'center' }}>
          <input
            type="checkbox"
            checked={u !== null}
            onChange={(e) => setDraft({ ...draft, utility: e.target.checked ? DEFAULT_UTILITY : null })}
          />
          Estimate utility
        </label>
      </div>
      {u && (
        <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap', marginBottom: 12 }}>
          <label style={label}>
            SD of performance ($/yr)
            <input style={input} type="number" value={u.sd_y} onChange={(e) => setU('sd_y', e.target.value)} />
          </label>
          <label style={label}>
            Selection ratio
            <input style={input} type="number" step="0.05" value={u.selection_ratio} onChange={(e) => setU('selection_ratio', e.target.value)} />
          </label>
          <label style={label}>
            Tenure (years)
            <input style={input} type="number" step="0.5" value={u.tenure_years} onChange={(e) => setU('tenure_years', e.target.value)} />
          </label>
          <label style={label}>
            Hires
            <input style={input} type="number" value={u.n_hired} onChange={(e) => setU('n_hired', e.target.value)} />
          </label>
          <label style={label}>
            Cost per assessment ($)
            <input style={input} type="number" value={u.cost_per_assessment} onChange={(e) => setU('cost_per_assessment', e.target.value)} />
          </label>
        </div>
      )}
      <p style={small}>
        Predictive: candidates were assessed before hire and hired regardless of their orchid scores (the
        gold standard; range restriction is corrected). Concurrent: current employees took the assessment.
        The default rating reliability, 0.52, is the meta-analytic interrater reliability of supervisory
        ratings; replace it with your own if you have two raters per employee.
      </p>
      <button style={button} onClick={() => onSave(draft)} disabled={busy}>
        Save design
      </button>
    </section>
  );
}

export default function ValidityPage() {
  const [report, setReport] = useState<ValidityReport | null>(null);
  const [config, setConfig] = useState<StudyConfig | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const auth = useMemo(() => {
    const token = getTokenFromCookie();
    const tenant = token ? decodeTenantId(token) : null;
    return token && tenant ? { token, tenant } : null;
  }, []);

  const load = useCallback(async () => {
    if (!auth) return;
    setError(null);
    try {
      setConfig(await getValidityStudy(auth.token, auth.tenant));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    try {
      setReport(await getValidityReport(auth.token, auth.tenant));
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      if (!msg.includes('404')) setError(msg);
    }
  }, [auth]);

  useEffect(() => {
    void load();
  }, [load]);

  const act = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (!auth) {
    return <div style={{ padding: 40, ...small }}>Sign in to view the validity study.</div>;
  }

  const byCriterion = (criterion: string) =>
    (report?.coefficients ?? []).filter((c) => c.criterion === criterion);

  return (
    <div style={{ maxWidth: 1100, margin: '0 auto', padding: '32px 16px' }}>
      <Eyebrow>Validity</Eyebrow>
      <h1 style={{ fontFamily: 'var(--fd)', fontSize: 34, color: 'var(--primary)', margin: '8px 0 16px' }}>
        Criterion validity study
      </h1>
      <div style={{ ...card, borderLeft: '4px solid var(--gold)', background: '#FFFBF0' }}>
        <p style={{ ...small, color: 'var(--primary)', margin: 0 }}>
          This page asks whether orchid scores, taken before hire, go with how your hires perform 6+ months
          later. It studies the instrument in your organisation; it never scores or ranks a person, and
          criterion data is never fed back into scoring. Upload post-hire records through{' '}
          <code>POST /validity/criteria</code>. Coefficients from fewer than 30 hires are withheld. Only
          sessions scored under the current major scoring version are included.
        </p>
      </div>

      {config && (
        <StudyForm
          config={config}
          busy={busy}
          onSave={(c) => act(async () => setConfig(await putValidityStudy(auth.token, auth.tenant, c)))}
        />
      )}

      <div style={{ display: 'flex', gap: 12, alignItems: 'center', marginBottom: 20, flexWrap: 'wrap' }}>
        <button
          style={button}
          disabled={busy}
          onClick={() => act(async () => setReport(await runValidityStudy(auth.token, auth.tenant)))}
        >
          {busy ? 'Working…' : 'Run study now'}
        </button>
        {report && (
          <span style={small}>
            Last run {new Date(report.generated_at).toLocaleString()} · {report.version}
          </span>
        )}
      </div>

      {error && <div style={{ ...card, ...small }}>{error}</div>}

      {report && (
        <>
          <section style={card}>
            <h2 style={h2}>Cohort</h2>
            <p style={small}>
              {report.n_assessed} candidates assessed · {report.n_with_criteria} hires with criterion data
              {report.n_too_early > 0 && ` · ${report.n_too_early} only measured before ${report.min_months_since_hire} months`}
              {report.n_unlinked > 0 && ` · ${report.n_unlinked} records without an orchid assessment`}
              {' · '}
              {report.design} design · composite ={' '}
              {report.composite_source === 'mfrm_theta' ? 'calibrated MFRM measure' : 'mean of dimension z-scores'}
            </p>
            <ul style={{ ...small, paddingLeft: 18, margin: 0 }}>
              {report.notes.map((n) => (
                <li key={n} style={{ marginBottom: 4 }}>
                  {n}
                </li>
              ))}
            </ul>
          </section>

          {Object.entries(CRITERIA).map(([key, title]) => (
            <section key={key} style={card}>
              <h2 style={{ ...h2, fontSize: 18 }}>{title}</h2>
              <CoefficientTable rows={byCriterion(key)} />
            </section>
          ))}

          {report.utility && (
            <section style={card}>
              <h2 style={h2}>Selection utility</h2>
              <p style={{ fontFamily: 'var(--fd)', fontSize: 28, color: 'var(--primary)', margin: '0 0 4px' }}>
                {money(report.utility.delta_u)}
              </p>
              <p style={small}>
                95% range {money(report.utility.delta_u_low)} to {money(report.utility.delta_u_high)} ·{' '}
                {money(report.utility.per_hire)} per hire · operational validity{' '}
                {report.utility.validity.toFixed(2)} against {CRITERIA[report.utility.criterion]} · mean
                standardised score of those selected {report.utility.z_selected.toFixed(2)} ·{' '}
                {report.utility.n_assessed} assessed. Brogden–Cronbach–Gleser model; the inputs are yours and
                the estimate is only as good as they are.
              </p>
            </section>
          )}

          <section style={card}>
            <h2 style={h2}>Correlations between dimensions</h2>
            <p style={small}>
              Across every assessed candidate. Low correlations mean the dimensions measure different
              things; high ones (above ~0.7) suggest overlap.
            </p>
            <div style={{ overflowX: 'auto' }}>
              <table style={{ borderCollapse: 'collapse', width: '100%' }}>
                <thead>
                  <tr>
                    {['Dimension', 'Dimension', 'n', 'r'].map((h, i) => (
                      <th key={`${h}-${i}`} style={th}>
                        {h}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {report.dimension_correlations.map((d) => (
                    <tr key={`${d.a}-${d.b}`}>
                      <td style={td}>{pretty(d.a)}</td>
                      <td style={td}>{pretty(d.b)}</td>
                      <td style={td}>{d.n}</td>
                      <td style={{ ...td, color: d.r !== null && Math.abs(d.r) > 0.7 ? '#7A4F00' : undefined }}>
                        {f2(d.r)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </div>
  );
}
