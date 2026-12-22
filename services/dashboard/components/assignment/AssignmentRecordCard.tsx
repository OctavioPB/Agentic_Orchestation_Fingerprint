/**
 * The audit record of how a session's form was chosen (Sprint 27, ADR-022).
 * Shown on the session page only when the session was started from a template.
 */
import type { AssignmentRecord } from '@/services/api';
import { CALIBRATION_LABEL, POOL_LABEL, outcomeOf } from '@/lib/assignment';
import Eyebrow from '@/components/ui/Eyebrow';

const small: React.CSSProperties = { fontFamily: 'var(--fb)', fontSize: 13, color: 'var(--mid)' };
const label: React.CSSProperties = {
  fontFamily: 'var(--fb)',
  fontSize: 10,
  letterSpacing: '1.5px',
  textTransform: 'uppercase',
  color: 'var(--mid)',
};
const value: React.CSSProperties = { fontFamily: 'var(--fb)', fontSize: 14, color: 'var(--primary)', marginTop: 2 };
const cell: React.CSSProperties = {
  fontFamily: 'var(--fb)',
  fontSize: 13,
  padding: '6px 8px',
  borderBottom: '1px solid var(--primary-10)',
  textAlign: 'left',
};

function Fact({ name, children }: { name: string; children: React.ReactNode }) {
  return (
    <div>
      <dt style={label}>{name}</dt>
      <dd style={{ ...value, margin: 0 }}>{children}</dd>
    </div>
  );
}

export default function AssignmentRecordCard({ record }: { record: AssignmentRecord }) {
  const retake = record.attempt > 0;
  return (
    <div style={{ background: '#fff', borderRadius: 12, padding: 28, boxShadow: '0 1px 6px rgba(0,51,102,0.09)' }}>
      <Eyebrow>Form assignment</Eyebrow>
      <h3 style={{ fontFamily: 'var(--fb)', fontSize: 16, fontWeight: 600, color: '#0a1628', margin: '0 0 6px' }}>
        How this session&apos;s scenario was chosen
      </h3>
      <p style={{ ...small, margin: '0 0 16px' }}>
        Drawn at random from template {record.template_id}, among the least-used eligible forms. The record lets
        anyone re-derive the draw.
      </p>

      <div style={{ marginBottom: 16 }}>
        <div style={label}>Form assigned</div>
        <div style={{ ...value, fontFamily: 'Courier New, monospace', fontSize: 15, wordBreak: 'break-all' }}>
          {record.scenario_id}
        </div>
      </div>

      <dl
        style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))',
          gap: 16,
          margin: '0 0 20px',
        }}
      >
        <Fact name="Calibration">{CALIBRATION_LABEL[record.calibration]}</Fact>
        <Fact name="Pool">{POOL_LABEL[record.pool]}</Fact>
        <Fact name="Attempt">{retake ? `Retake (attempt ${record.attempt + 1})` : 'First attempt'}</Fact>
        <Fact name="Drawn among">
          {record.band.length} form{record.band.length === 1 ? '' : 's'}
        </Fact>
        <Fact name="Policy">
          {record.version} · field test {record.field_test ? 'on' : 'off'}
        </Fact>
      </dl>

      {record.pool === 'field_test' && (
        <p style={{ ...small, color: '#7A4F00', fontWeight: 600 }}>
          Field-test form: not yet shown to be as difficult as the parent. Compare this session&apos;s scores with
          sessions on other forms with care.
        </p>
      )}

      <details>
        <summary style={{ ...small, color: 'var(--primary)', cursor: 'pointer', fontWeight: 600 }}>
          Every form considered ({record.eligibility.length})
        </summary>
        <div style={{ overflowX: 'auto', marginTop: 10 }}>
          <table style={{ borderCollapse: 'collapse', width: '100%', minWidth: 720 }}>
            <thead>
              <tr>
                {['Form', 'Domain', 'Calibration', 'Outcome'].map((h) => (
                  <th key={h} scope="col" style={{ ...cell, ...label }}>
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {record.eligibility.map((f) => {
                const o = outcomeOf(f);
                const chosen = f.scenario_id === record.scenario_id;
                return (
                  <tr key={f.scenario_id} style={chosen ? { background: 'var(--primary-10)' } : undefined}>
                    <td style={{ ...cell, fontFamily: 'Courier New, monospace', fontSize: 12 }}>
                      {f.scenario_id}
                      {chosen && <span style={{ fontFamily: 'var(--fb)', fontWeight: 600 }}> · assigned</span>}
                    </td>
                    <td style={cell}>{f.domain_pack}</td>
                    <td style={cell}>{CALIBRATION_LABEL[f.calibration]}</td>
                    <td style={{ ...cell, color: o.color, fontWeight: 600 }}>{o.text}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <p style={{ ...small, fontSize: 12, marginTop: 10, wordBreak: 'break-all' }}>
          Seed {record.seed} · assignment {record.assignment_id}
        </p>
      </details>
    </div>
  );
}
