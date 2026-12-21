'use client';

/**
 * Form assignment (Sprint 27, ADR-022).
 *
 * Read-only preview of what POST /sessions with a template_id would do right now: which
 * forms of the template a candidate could be assigned, which pool each sits in, and why
 * the others are excluded. Sessions are not started here: the orchestrator starts them,
 * because it also provisions the sandbox.
 */

import { useCallback, useEffect, useState } from 'react';
import { useTenantAuth } from '@/lib/useTenantAuth';
import { getAssignmentTemplates, getTemplatePool } from '@/services/api';
import type { TemplatePool, TemplateSummary } from '@/services/api';
import { CALIBRATION_LABEL, outcomeOf } from '@/lib/assignment';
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
const label: React.CSSProperties = {
  fontFamily: 'var(--fb)',
  fontSize: 10,
  letterSpacing: '1.5px',
  textTransform: 'uppercase',
  color: 'var(--mid)',
};
const th: React.CSSProperties = {
  ...label,
  textAlign: 'left',
  padding: '6px 8px',
  borderBottom: '1px solid var(--primary-10)',
};
const td: React.CSSProperties = {
  fontFamily: 'var(--fb)',
  fontSize: 13,
  padding: '8px',
  borderBottom: '1px solid var(--primary-10)',
  verticalAlign: 'top',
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
  border: '1px solid var(--primary-30)',
  borderRadius: 8,
  padding: '8px 12px',
  minWidth: 0,
  width: 260,
  maxWidth: '100%',
};

function TemplatePicker({
  templates,
  selected,
  onSelect,
}: {
  templates: TemplateSummary[];
  selected: string | null;
  onSelect: (id: string) => void;
}) {
  return (
    <div role="radiogroup" aria-label="Scenario template" style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
      {templates.map((t) => {
        const on = t.template_id === selected;
        return (
          <button
            key={t.template_id}
            role="radio"
            aria-checked={on}
            onClick={() => onSelect(t.template_id)}
            style={{
              textAlign: 'left',
              cursor: 'pointer',
              background: on ? 'var(--primary-10)' : 'var(--white)',
              border: `1px solid ${on ? 'var(--primary)' : 'var(--primary-10)'}`,
              borderRadius: 10,
              padding: '12px 16px',
              minWidth: 200,
            }}
          >
            <div style={{ fontFamily: 'var(--fd)', fontSize: 17, color: 'var(--primary)' }}>{t.template_id}</div>
            <div style={small}>
              {t.n_forms} form{t.n_forms === 1 ? '' : 's'} · parent {t.parent_scenario_id}
            </div>
          </button>
        );
      })}
    </div>
  );
}

function PoolSummary({ pool }: { pool: TemplatePool }) {
  const operational = pool.forms.filter((f) => f.pool === 'operational').length;
  const fieldTest = pool.forms.filter((f) => f.pool === 'field_test').length;
  const excluded = pool.forms.length - operational - fieldTest;
  const none = operational + fieldTest === 0;
  return (
    <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', marginBottom: 16 }}>
      {[
        ['Operational', operational],
        ['Field test', fieldTest],
        ['Excluded', excluded],
      ].map(([name, n]) => (
        <div
          key={name}
          style={{ background: 'var(--primary-10)', borderRadius: 8, padding: '10px 16px', minWidth: 96 }}
        >
          <div style={label}>{name}</div>
          <div style={{ fontFamily: 'var(--fd)', fontSize: 22, color: 'var(--primary)', lineHeight: 1.1 }}>{n}</div>
        </div>
      ))}
      <p
        role="status"
        style={{
          ...small,
          flex: '1 1 260px',
          margin: 0,
          alignSelf: 'center',
          color: none ? '#7A1E1E' : 'var(--primary)',
          fontWeight: none ? 600 : 400,
        }}
      >
        {none
          ? 'A session requested with this template would be refused right now (HTTP 409): no form is eligible.'
          : 'A session requested with this template would draw one eligible form at random, favouring the least-used.'}
      </p>
    </div>
  );
}

function PoolTable({ pool }: { pool: TemplatePool }) {
  return (
    <>
      <p id="pool-caption" style={{ ...small, margin: '0 0 8px' }}>
        Every form of {pool.template_id}, in the order the engine checks them.
      </p>
      <div style={{ overflowX: 'auto' }}>
        <table aria-describedby="pool-caption" style={{ borderCollapse: 'collapse', width: '100%', minWidth: 720 }}>
          <thead>
            <tr>
              {['Form', 'Domain', 'Calibration', 'Outcome'].map((h) => (
                <th key={h} scope="col" style={th}>
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {pool.forms.map((f) => {
              const o = outcomeOf(f);
              return (
                <tr key={f.scenario_id}>
                  <td style={{ ...td, fontFamily: 'Courier New, monospace', fontSize: 12 }}>{f.scenario_id}</td>
                  <td style={td}>{f.domain_pack}</td>
                  <td style={td}>{CALIBRATION_LABEL[f.calibration]}</td>
                  <td style={{ ...td, color: o.color, fontWeight: 600 }}>{o.text}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </>
  );
}

export default function AssignmentPage() {
  const { auth, ready } = useTenantAuth();
  const [templates, setTemplates] = useState<TemplateSummary[] | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [candidate, setCandidate] = useState('');
  const [fieldTest, setFieldTest] = useState(false);
  const [pool, setPool] = useState<TemplatePool | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!auth) return;
    getAssignmentTemplates(auth.token, auth.tenant)
      .then((ts) => {
        setTemplates(ts);
        if (ts.length > 0) setSelected((cur) => cur ?? ts[0].template_id);
      })
      .catch((e: unknown) => setError(e instanceof Error ? e.message : String(e)));
  }, [auth]);

  const check = useCallback(
    async (candidateId: string) => {
      if (!auth || !selected) return;
      setBusy(true);
      setError(null);
      try {
        setPool(
          await getTemplatePool(
            selected,
            { candidateId: candidateId.trim() || undefined, fieldTest },
            auth.token,
            auth.tenant,
          ),
        );
      } catch (e) {
        setPool(null);
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setBusy(false);
      }
    },
    [auth, selected, fieldTest],
  );

  // Template and field-test changes apply at once; the candidate id applies on submit.
  useEffect(() => {
    void check(candidate);
  }, [selected, fieldTest, auth]);

  if (!ready) return null;
  if (!auth) {
    return <div style={{ padding: 40, ...small }}>Sign in to view form assignment.</div>;
  }

  return (
    <div style={{ maxWidth: 1100, margin: '0 auto', padding: '32px 16px' }}>
      <Eyebrow>Assignment</Eyebrow>
      <h1 style={{ fontFamily: 'var(--fd)', fontSize: 34, color: 'var(--primary)', margin: '8px 0 16px' }}>
        Which form a candidate gets
      </h1>
      <div style={{ ...card, borderLeft: '4px solid var(--gold)', background: '#FFFBF0' }}>
        <p style={{ ...small, color: 'var(--primary)', margin: 0 }}>
          When your integration starts a session with a <code>template_id</code>, orchid picks one form of that
          scenario: the parent or one of its generated variants. A form is eligible only if it passed QA review
          and has enough AI-solo runs to measure efficiency against. A retake never repeats a form or a domain.
          Among eligible forms the pick is random, favouring the least-used, so every form&apos;s candidates come
          from the same population. Each session page shows its own assignment record. Sessions are started by
          your integration, not from this page.
        </p>
      </div>

      {error && <div style={{ ...card, ...small, color: '#7A1E1E' }}>{error}</div>}

      {templates && templates.length === 0 && (
        <div style={{ ...card, ...small }}>No scenario templates are published yet.</div>
      )}

      {templates && templates.length > 0 && (
        <section style={card}>
          <h2 style={h2}>Template</h2>
          <TemplatePicker templates={templates} selected={selected} onSelect={setSelected} />

          <form
            onSubmit={(e) => {
              e.preventDefault();
              void check(candidate);
            }}
            style={{ display: 'flex', gap: 16, alignItems: 'flex-end', flexWrap: 'wrap', marginTop: 20 }}
          >
            <label style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              <span style={label}>Candidate ID (optional)</span>
              <input
                style={input}
                value={candidate}
                onChange={(e) => setCandidate(e.target.value)}
                placeholder="For a retake: excludes forms already seen"
              />
            </label>
            <button type="submit" style={button} disabled={busy || !selected}>
              {busy ? 'Checking…' : 'Check pool'}
            </button>
            <label style={{ display: 'flex', gap: 8, alignItems: 'center', ...small, color: 'var(--primary)' }}>
              <input type="checkbox" checked={fieldTest} onChange={(e) => setFieldTest(e.target.checked)} />
              Field test: also use forms not yet shown parallel
            </label>
          </form>
          {fieldTest && (
            <p style={{ ...small, marginTop: 8 }}>
              With field test on, by default at most 20% of assignments go to uncalibrated forms. Their sessions are what
              calibrates them.
            </p>
          )}
        </section>
      )}

      {pool && (
        <section style={card} aria-busy={busy}>
          <h2 style={h2}>Eligible forms</h2>
          <PoolSummary pool={pool} />
          <PoolTable pool={pool} />
        </section>
      )}
    </div>
  );
}
