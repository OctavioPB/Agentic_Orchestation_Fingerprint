'use client';

/**
 * Measurement (Sprint 16, ADR-012).
 *
 * The tenant's psychometric calibration: the many-facet Rasch scale (scenario difficulty,
 * dimension difficulty, rater severity — Shadow Agent drift) and the latent profiles per
 * scenario version. Aggregates only. Measures sit next to the scores; they never replace
 * them, and nothing here is a hiring signal.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { decodeTenantId, getTokenFromCookie } from '@/lib/auth';
import { getPsychometricCalibration, runPsychometricCalibration } from '@/services/api';
import type { FacetElement, FormsReport, ProfileModel, PsychometricReport } from '@/services/api';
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

const STATUS: Record<string, { text: string; color: string }> = {
  calibrated: { text: 'Calibrated', color: '#0D5C3A' },
  exploratory: { text: 'Exploratory (<200 per scenario)', color: '#7A4F00' },
  insufficient_data: { text: 'Not fitted (too few candidates)', color: '#7A1E1E' },
};

const LINKING: Record<string, string> = {
  single_scenario: 'One scenario: no equating needed.',
  common_persons:
    'Scenarios linked by candidates who took more than one: difficulties are on one scale.',
  equivalent_groups:
    'Scenarios are not linked by common candidates: difficulties assume each scenario drew candidates from the same population.',
  none: 'No data.',
};

function Badge({ status }: { status: string }) {
  const s = STATUS[status] ?? { text: status, color: 'var(--mid)' };
  return (
    <span style={{ ...small, color: s.color, fontWeight: 600, border: `1px solid ${s.color}`, borderRadius: 6, padding: '2px 8px' }}>
      {s.text}
    </span>
  );
}

function FacetTable({ title, rows, note }: { title: string; rows: FacetElement[]; note: string }) {
  return (
    <div style={{ marginBottom: 20 }}>
      <h3 style={{ ...h2, fontSize: 17 }}>{title}</h3>
      <p style={small}>{note}</p>
      <div style={{ overflowX: 'auto' }}>
        <table style={{ borderCollapse: 'collapse', width: '100%' }}>
          <thead>
            <tr>
              {['Element', 'Measure (logits)', 'SE', 'Obs', 'Infit', 'Outfit', ''].map((h) => (
                <th key={h} style={th}>
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.element}>
                <td style={td}>{r.element}</td>
                <td style={{ ...td, fontVariantNumeric: 'tabular-nums' }}>{r.measure.toFixed(2)}</td>
                <td style={td}>{r.se?.toFixed(2) ?? '—'}</td>
                <td style={td}>{r.n_obs}</td>
                <td style={td}>{r.infit?.toFixed(2) ?? '—'}</td>
                <td style={td}>{r.outfit?.toFixed(2) ?? '—'}</td>
                <td style={{ ...td, color: '#7A1E1E' }}>{r.misfit ? 'Misfit' : ''}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Profiles({ scenario, model }: { scenario: string; model: ProfileModel }) {
  return (
    <div style={{ marginBottom: 20 }}>
      <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
        <h3 style={{ ...h2, fontSize: 17, margin: 0 }}>{scenario}</h3>
        <Badge status={model.status} />
      </div>
      <p style={small}>
        {model.n_persons} candidates with complete scores
        {model.n_excluded > 0 && ` (${model.n_excluded} excluded)`}
        {model.k !== null && ` · ${model.k} profile${model.k === 1 ? '' : 's'} chosen by BIC`}
        {model.entropy !== null && ` · classification entropy ${model.entropy.toFixed(2)}`}
        {model.reason && ` · ${model.reason}`}
      </p>
      {model.profiles.map((p) => (
        <div key={p.profile_id} style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 8 }}>
          <div style={{ width: 160, height: 10, background: 'var(--primary-10)', borderRadius: 5, flexShrink: 0 }}>
            <div style={{ width: `${p.share * 100}%`, height: '100%', background: 'var(--primary-60)', borderRadius: 5 }} />
          </div>
          <span style={{ ...small, color: 'var(--primary)', fontWeight: 600, width: 48 }}>{Math.round(p.share * 100)}%</span>
          <span style={small}>
            Profile {p.profile_id}: {p.label}
          </span>
        </div>
      ))}
    </div>
  );
}

const FORM_STATUS: Record<string, { text: string; color: string }> = {
  parallel: { text: 'Parallel form', color: '#0D5C3A' },
  different: { text: 'Different difficulty', color: '#7A1E1E' },
  undetermined: { text: 'Undetermined', color: '#7A4F00' },
  not_calibrated: { text: 'No data yet', color: 'var(--mid)' },
};

const RADICAL: Record<string, string> = {
  intercept: 'Intercept',
  chaos_earlier_10min: 'Chaos 10 min earlier',
  n_faults: 'Each active agent fault',
  fault_turn_offset: 'Each turn of fault delay',
};

function Forms({ report }: { report: FormsReport }) {
  const m = report.model;
  return (
    <div style={{ marginBottom: 20 }}>
      <h3 style={{ ...h2, fontSize: 17 }}>{report.template_id}</h3>
      <p style={small}>
        Parent: {report.parent_scenario_id ?? '—'} · a variant is a parallel form when its difficulty is within
        ±{report.margin} logits of the parent with 90% confidence.
      </p>
      <div style={{ overflowX: 'auto', marginBottom: 12 }}>
        <table style={{ borderCollapse: 'collapse', width: '100%' }}>
          <thead>
            <tr>
              {['Variant', 'Domain', 'Difficulty', 'vs parent', ''].map((h, i) => (
                <th key={`${h}-${i}`} style={th}>
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {report.forms.map((f) => {
              const s = FORM_STATUS[f.status];
              return (
                <tr key={f.scenario_id}>
                  <td style={{ ...td, fontSize: 12 }}>{f.scenario_id}</td>
                  <td style={td}>{f.domain_pack}</td>
                  <td style={td}>{f.delta === null ? '—' : `${f.delta.toFixed(2)} ± ${f.se?.toFixed(2)}`}</td>
                  <td style={td}>{f.diff_from_parent === null ? '—' : f.diff_from_parent.toFixed(2)}</td>
                  <td style={{ ...td, color: s.color, fontWeight: 600 }}>{s.text}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {m.status === 'fitted' ? (
        <>
          <p style={small}>
            What makes a variant harder (logits, 95% CI; {m.n_variants} calibrated scenarios, reference domain{' '}
            {m.reference_pack}):
          </p>
          <ul style={{ ...small, paddingLeft: 18 }}>
            {m.coefficients
              .filter((c) => c.name !== 'intercept')
              .map((c) => (
                <li key={c.name}>
                  {RADICAL[c.name] ?? `Domain ${c.name.replace('pack:', '')}`}: {c.estimate >= 0 ? '+' : ''}
                  {c.estimate.toFixed(2)} ({c.ci_low.toFixed(2)} to {c.ci_high.toFixed(2)})
                </li>
              ))}
          </ul>
          {m.flagged_packs.length > 0 && (
            <p style={{ ...small, color: '#7A1E1E' }}>
              Domain vocabulary changes difficulty for: {m.flagged_packs.join(', ')}. Review these packs before using
              their variants as parallel forms.
            </p>
          )}
        </>
      ) : (
        <p style={small}>Difficulty model not fitted yet: {m.reason}</p>
      )}
    </div>
  );
}

export default function MeasurementPage() {
  const [report, setReport] = useState<PsychometricReport | null>(null);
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
      setReport(await getPsychometricCalibration(auth.token, auth.tenant));
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg.includes('404') ? 'No calibration yet. Run one to fill this page.' : msg);
    }
  }, [auth]);

  useEffect(() => {
    void load();
  }, [load]);

  const run = async () => {
    if (!auth) return;
    setBusy(true);
    setError(null);
    try {
      setReport(await runPsychometricCalibration(auth.token, auth.tenant));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (!auth) {
    return <div style={{ padding: 40, ...small }}>Sign in to view measurement.</div>;
  }

  const m = report?.mfrm;

  return (
    <div style={{ maxWidth: 1100, margin: '0 auto', padding: '32px 16px' }}>
      <Eyebrow>Measurement</Eyebrow>
      <h1 style={{ fontFamily: 'var(--fd)', fontSize: 34, color: 'var(--primary)', margin: '8px 0 16px' }}>
        Calibrated scale and profiles
      </h1>
      <div style={{ ...card, borderLeft: '4px solid var(--gold)', background: '#FFFBF0' }}>
        <p style={{ ...small, color: 'var(--primary)', margin: 0 }}>
          Measures are reported next to each session&apos;s scores and never replace them. They describe
          how orchestration behaviour varies across your candidates; they are not a hiring
          recommendation. Below 200 candidates per scenario, read every number here as exploratory.
          Only sessions scored under the current major scoring version are included; re-score older
          sessions to bring them in. Each session page shows which dimensions moved its measure.
        </p>
      </div>

      <div style={{ display: 'flex', gap: 12, alignItems: 'center', marginBottom: 20, flexWrap: 'wrap' }}>
        <button style={button} onClick={run} disabled={busy}>
          {busy ? 'Calibrating…' : 'Recalibrate now'}
        </button>
        {report && (
          <span style={small}>
            Last calibrated {new Date(report.generated_at).toLocaleString()} · {report.version}
          </span>
        )}
      </div>

      {error && <div style={{ ...card, ...small }}>{error}</div>}

      {m && (
        <section style={card}>
          <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap', marginBottom: 8 }}>
            <h2 style={{ ...h2, margin: 0 }}>Many-facet Rasch scale</h2>
            <Badge status={m.status} />
          </div>
          <p style={small}>
            {m.n_persons} candidates · {m.n_obs} observations
            {m.person_reliability !== null && ` · person reliability ${m.person_reliability.toFixed(2)}`}
            {m.sigma !== null && ` · ability SD ${m.sigma.toFixed(2)} logits`}
            {!m.converged && m.status !== 'insufficient_data' && ' · did not converge'}
          </p>
          <p style={small}>{m.reason ?? LINKING[m.linking_design]}</p>
          {m.status !== 'insufficient_data' && (
            <>
              <FacetTable
                title="Scenario difficulty"
                rows={m.scenarios}
                note="Higher = harder. The same behaviour on a harder scenario places a candidate higher on the scale."
              />
              <FacetTable
                title="Dimension difficulty"
                rows={m.items}
                note="Higher = harder to score well on. Centred at zero."
              />
              <FacetTable
                title="Rater severity"
                rows={m.raters}
                note="Centred within each dimension. A spread between Shadow Agent models or rubric versions is judge drift, corrected on the scale."
              />
            </>
          )}
        </section>
      )}

      {report?.forms && Object.keys(report.forms).length > 0 && (
        <section style={card}>
          <h2 style={h2}>Generated scenario variants</h2>
          <p style={small}>
            Variants generated from a scenario template (new domain vocabulary, different chaos timing or agent
            faults). Each is its own scenario on the scale above; this checks which can stand in for the parent.
          </p>
          {Object.values(report.forms).map((f) => (
            <Forms key={f.template_id} report={f} />
          ))}
        </section>
      )}

      {report && (
        <section style={card}>
          <h2 style={h2}>Latent profiles</h2>
          <p style={small}>
            Data-driven styles per scenario version (Gaussian mixture, number of profiles by BIC).
            Labels describe the profile means; they are not judgements.
          </p>
          {Object.entries(report.profiles).map(([sid, model]) => (
            <Profiles key={sid} scenario={sid} model={model} />
          ))}
        </section>
      )}
    </div>
  );
}
