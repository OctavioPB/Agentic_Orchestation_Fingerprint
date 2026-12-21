/**
 * Strategy map (F8, scoring 3.0.0): the session's candidate actions decoded into incident
 * phases by a versioned hidden Markov model, drawn as a timeline ribbon, with the
 * post-chaos checklist against the reference path diagnose → repair → verify.
 *
 * No hooks or browser APIs: renders as a server or client component.
 */
import type { StrategyMapData } from '@/services/api';
import type { ChaosChecklist } from '@/lib/scores';

// Ordinal ramp: the phases are a progression, so lightness carries the order and gold
// marks the phase the methodology ends on.
const PHASE_COLOR: Record<string, string> = {
  orient: '#99BBDD',
  diagnose: '#336699',
  repair: '#003366',
  verify: '#C8982A',
};
const PHASE_LABEL: Record<string, string> = {
  orient: 'Orient',
  diagnose: 'Diagnose',
  repair: 'Repair',
  verify: 'Verify',
};
const CHAOS_COLOR = '#E03448';

const W = 800;
const X0 = 8;
const X1 = W - 8;
const RIBBON_Y = 28;
const RIBBON_H = 30;

function fmtTime(sec: number): string {
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return s ? `${m}m ${s}s` : `${m}m`;
}

interface Props {
  map: StrategyMapData;
  checklist: ChaosChecklist | null;
}

export default function StrategyMap({ map, checklist }: Props) {
  const last = map.segments.length ? map.segments[map.segments.length - 1].end_sec : 0;
  const total = Math.max(map.session_sec ?? 0, last, map.chaos_at_sec ?? 0, 1);
  const xOf = (sec: number) => X0 + (Math.min(sec, total) / total) * (X1 - X0);
  const tickStep = total > 3600 ? 1200 : total > 1200 ? 600 : 300;
  const ticks: number[] = [];
  for (let t = 0; t <= total; t += tickStep) ticks.push(t);

  return (
    <div>
      <svg
        viewBox={`0 0 ${W} 96`}
        width="100%"
        style={{ display: 'block' }}
        role="img"
        aria-label="Incident phases over the session timeline"
      >
        {/* Empty track: time with no decoded action is still session time */}
        <rect x={X0} y={RIBBON_Y} width={X1 - X0} height={RIBBON_H} rx={4} fill="#E0EAF4" />
        {map.segments.map((seg, i) => {
          const x = xOf(seg.start_sec);
          const w = Math.max(2, xOf(seg.end_sec) - x);
          return (
            <rect
              key={i}
              x={x}
              y={RIBBON_Y}
              width={w}
              height={RIBBON_H}
              fill={PHASE_COLOR[seg.phase] ?? '#6B7280'}
            >
              <title>
                {`${PHASE_LABEL[seg.phase] ?? seg.phase}: ${fmtTime(seg.start_sec)} – ${fmtTime(seg.end_sec)} · ${seg.n_actions} action${seg.n_actions === 1 ? '' : 's'}`}
              </title>
            </rect>
          );
        })}
        {map.chaos_at_sec != null && (
          <g>
            <line
              x1={xOf(map.chaos_at_sec)}
              x2={xOf(map.chaos_at_sec)}
              y1={RIBBON_Y - 14}
              y2={RIBBON_Y + RIBBON_H + 4}
              stroke={CHAOS_COLOR}
              strokeWidth={2}
              strokeDasharray="4 3"
            />
            <text
              x={xOf(map.chaos_at_sec) + 5}
              y={RIBBON_Y - 6}
              fontFamily="var(--fb)"
              fontSize={11}
              fontWeight={700}
              fill={CHAOS_COLOR}
            >
              Chaos fault
            </text>
          </g>
        )}
        {ticks.map((t) => (
          <text
            key={t}
            x={xOf(t)}
            y={RIBBON_Y + RIBBON_H + 18}
            fontFamily="var(--fb)"
            fontSize={10}
            fill="#6B7280"
            textAnchor={t === 0 ? 'start' : 'middle'}
          >
            {fmtTime(t)}
          </text>
        ))}
      </svg>

      {/* Legend with phase shares */}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 18, marginTop: 10 }}>
        {map.phases.map((phase) => (
          <div key={phase} style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
            <span
              style={{
                width: 12,
                height: 12,
                borderRadius: 3,
                background: PHASE_COLOR[phase] ?? '#6B7280',
                display: 'inline-block',
              }}
            />
            <span style={{ fontFamily: 'var(--fb)', fontSize: 12, color: '#374151' }}>
              {PHASE_LABEL[phase] ?? phase}{' '}
              <span style={{ color: 'var(--mid)' }}>
                {Math.round((map.phase_share[phase] ?? 0) * 100)}%
              </span>
            </span>
          </div>
        ))}
      </div>

      {checklist && <Checklist checklist={checklist} />}

      <p style={{ fontFamily: 'var(--fb)', fontSize: 11.5, color: 'var(--mid)', lineHeight: 1.6, marginTop: 14 }}>
        {map.n_actions} candidate actions (prompts, corrections, terminal commands) decoded by model{' '}
        {map.model_version}. Its parameters are expert-set until beta data allows fitting them; the
        reference path is an incident methodology, not a profile of real engineers.
      </p>
    </div>
  );
}

function Checklist({ checklist: c }: { checklist: ChaosChecklist }) {
  const repairText =
    c.repairCredit >= 1
      ? 'Repaired after diagnosing'
      : c.repairCredit > 0
        ? 'Repaired without diagnosing first, then checked it (half credit)'
        : c.repaired
          ? 'Repaired without diagnosing or checking it (no credit)'
          : 'No repair observed';
  const rows: { ok: boolean | 'partial'; text: string }[] = [
    {
      ok: c.diagnosed,
      text: c.diagnosed
        ? `Diagnosed from evidence ${c.diagnoseLatencySec != null ? `${fmtTime(c.diagnoseLatencySec)} after the fault` : ''}`
        : 'Never diagnosed from evidence (questions alone do not count)',
    },
    { ok: c.repairCredit >= 1 ? true : c.repairCredit > 0 ? 'partial' : false, text: repairText },
    { ok: c.verified, text: c.verified ? 'Verified the recovery' : 'Did not verify the recovery' },
  ];
  return (
    <div
      style={{
        marginTop: 18,
        padding: '14px 16px',
        borderLeft: '3px solid #C8982A',
        background: '#F4F6F9',
        borderRadius: 8,
      }}
    >
      <div
        style={{
          fontFamily: 'var(--fb)',
          fontSize: 10,
          fontWeight: 700,
          letterSpacing: '1.5px',
          textTransform: 'uppercase',
          color: '#C8982A',
          marginBottom: 8,
        }}
      >
        After the chaos fault
      </div>
      {rows.map((r, i) => (
        <div key={i} style={{ display: 'flex', gap: 10, alignItems: 'baseline', marginBottom: 4 }}>
          <span
            aria-hidden
            style={{
              fontFamily: 'var(--fb)',
              fontSize: 13,
              fontWeight: 700,
              width: 14,
              color: r.ok === true ? '#27B97C' : r.ok === 'partial' ? '#C8982A' : '#E03448',
            }}
          >
            {r.ok === true ? '✓' : r.ok === 'partial' ? '½' : '✗'}
          </span>
          <span style={{ fontFamily: 'var(--fb)', fontSize: 12.5, color: '#374151' }}>{r.text}</span>
        </div>
      ))}
      {c.recovery && (
        <div style={{ fontFamily: 'var(--fb)', fontSize: 11.5, color: 'var(--mid)', marginTop: 6 }}>
          Sandbox recovery checks: {c.recovery.passed} of {c.recovery.total} passed (reported for context; not scored here).
        </div>
      )}
    </div>
  );
}
