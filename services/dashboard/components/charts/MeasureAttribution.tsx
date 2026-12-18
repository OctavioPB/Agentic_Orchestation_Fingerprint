'use client';
// Client component: per-bar hover tooltip state.

/**
 * Where a session's calibrated measure comes from (Sprint 19, ADR-015).
 *
 * Diverging bars of exact Shapley contributions (logits) around zero, the average
 * candidate. Positive and negative arms use a validated pair (#2A64A8 / brand gold);
 * the gold arm is below 3:1 contrast on white, so every bar also carries its signed
 * value as text and the table below is the non-visual view — colour is never the only
 * cue.
 */
import { useState } from 'react';
import type { CSSProperties } from 'react';
import type { SessionMeasurement } from '@/services/api';

const POSITIVE = '#2A64A8';
const NEGATIVE = 'var(--gold)';

const LABELS: Record<string, string> = {
  efficiency_ratio: 'Efficiency vs AI alone',
  trust_calibration: 'Trust calibration',
  correction_velocity: 'Correction velocity',
  decomposition_score: 'Task decomposition',
  chaos_resilience: 'Chaos resilience',
  verification: 'Verification',
};
const CATEGORY = ['below 0.25', '0.25–0.50', '0.50–0.75', '0.75 or above'];

const srOnly: CSSProperties = {
  position: 'absolute',
  width: 1,
  height: 1,
  overflow: 'hidden',
  clip: 'rect(0 0 0 0)',
  whiteSpace: 'nowrap',
};

function signed(x: number): string {
  return `${x > 0 ? '+' : x < 0 ? '−' : ''}${Math.abs(x).toFixed(2)}`;
}

export default function MeasureAttribution({ measurement }: { measurement: SessionMeasurement }) {
  const [hover, setHover] = useState<string | null>(null);
  const scale = measurement.scale;
  const small: CSSProperties = {
    fontFamily: 'var(--fb)',
    fontSize: 12,
    color: 'var(--mid)',
    lineHeight: 1.6,
  };

  if (scale.status !== 'measured' || scale.theta == null) {
    return (
      <p style={small}>
        {scale.status === 'not_calibrated'
          ? 'No calibration has been run for your organisation yet, so this session has no calibrated measure.'
          : `Not measured: ${scale.reason ?? 'not enough calibrated evidence'}.`}
      </p>
    );
  }

  const rows = [...scale.contributions].sort((a, b) => b.logits - a.logits);
  const extent = Math.max(0.5, ...rows.map((r) => Math.abs(r.logits)));
  const half = 42; // % of the track width per arm, leaving room for the value labels

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: 16, marginBottom: 6 }}>
        <span
          style={{
            fontFamily: "'Fraunces', Georgia, serif",
            fontSize: 28,
            fontWeight: 300,
            color: 'var(--dark)',
          }}
        >
          {signed(scale.theta)}
        </span>
        <span style={small}>
          logits{scale.psd != null ? ` ± ${scale.psd.toFixed(2)}` : ''}
          {scale.percentile != null
            ? ` · above ${Math.round(scale.percentile * 100)}% of the calibration population`
            : ''}
          {scale.calibration_status === 'exploratory' ? ' · exploratory calibration' : ''}
        </span>
      </div>
      <p style={{ ...small, margin: '0 0 14px' }}>
        How much each dimension moved this measure away from the average candidate (0). The
        contributions add up to the measure. A high score on a dimension most candidates
        also score high on contributes little.
      </p>

      <div role="img" aria-label="Contribution of each dimension to the calibrated measure">
        {rows.map((r) => {
          const w = (Math.abs(r.logits) / extent) * half;
          const pos = r.logits >= 0;
          const active = hover === r.dimension;
          return (
            <div
              key={r.dimension}
              onMouseEnter={() => setHover(r.dimension)}
              onMouseLeave={() => setHover(null)}
              style={{
                display: 'grid',
                gridTemplateColumns: '150px 1fr',
                alignItems: 'center',
                gap: 10,
                padding: '2px 0', // 2px gap between bars; the row is the hit target
                position: 'relative',
              }}
            >
              <span style={{ ...small, color: 'var(--dark)', fontSize: 12 }}>
                {LABELS[r.dimension] ?? r.dimension}
              </span>
              <div style={{ position: 'relative', height: 22 }}>
                <div
                  style={{
                    position: 'absolute',
                    left: '50%',
                    top: 0,
                    bottom: 0,
                    width: 1,
                    background: 'var(--mid)',
                    opacity: 0.5,
                  }}
                />
                <div
                  style={{
                    position: 'absolute',
                    top: 5,
                    height: 12,
                    width: `${w}%`,
                    left: pos ? '50%' : `${50 - w}%`,
                    background: pos ? POSITIVE : NEGATIVE,
                    // Rounded data-end, square at the zero baseline.
                    borderRadius: pos ? '0 4px 4px 0' : '4px 0 0 4px',
                    opacity: hover && !active ? 0.45 : 1,
                  }}
                />
                <span
                  style={{
                    position: 'absolute',
                    top: 3,
                    fontFamily: 'var(--fb)',
                    fontSize: 11,
                    color: 'var(--dark)',
                    ...(pos
                      ? { left: `calc(${50 + w}% + 6px)` }
                      : { right: `calc(${50 + w}% + 6px)` }),
                  }}
                >
                  {signed(r.logits)}
                </span>
                {active && (
                  <div
                    style={{
                      position: 'absolute',
                      zIndex: 2,
                      top: 24,
                      left: '50%',
                      transform: 'translateX(-50%)',
                      background: 'var(--dark)',
                      color: '#fff',
                      fontFamily: 'var(--fb)',
                      fontSize: 11,
                      lineHeight: 1.5,
                      padding: '6px 10px',
                      borderRadius: 6,
                      whiteSpace: 'nowrap',
                      pointerEvents: 'none',
                    }}
                  >
                    {LABELS[r.dimension] ?? r.dimension}: score {CATEGORY[r.category] ?? '—'}
                    <br />
                    {pos ? 'raised' : 'lowered'} the measure by {Math.abs(r.logits).toFixed(2)}{' '}
                    logits
                  </div>
                )}
              </div>
            </div>
          );
        })}
      </div>

      <table style={srOnly}>
        <caption>Contribution of each dimension to the calibrated measure, in logits</caption>
        <thead>
          <tr>
            <th>Dimension</th>
            <th>Score band</th>
            <th>Contribution</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.dimension}>
              <td>{LABELS[r.dimension] ?? r.dimension}</td>
              <td>{CATEGORY[r.category] ?? '—'}</td>
              <td>{signed(r.logits)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p style={{ ...small, fontSize: 11, marginTop: 10 }}>
        Exact Shapley values ({scale.attribution_version ?? 'shapley-1'}) on the many-facet
        Rasch scale ({scale.version ?? 'mfrm-1'}).
      </p>
    </div>
  );
}
