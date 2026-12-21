'use client';
// Client component: SVG geometry computed in browser

import type { TrustProfile } from '@/lib/scores';

/**
 * Trust profile from signal detection (scoring v2.0.0, scenario v2+).
 *
 * x = bias index b = H + F − 1   (left: over-trusting, right: over-skeptical)
 * y = discernment AUC = (1 + H − F) / 2
 *
 * Because H, F ∈ [0, 1], every reachable point lies inside the diamond
 * |2·AUC − 1| + |b| ≤ 1: top vertex = catches every error with no false alarms,
 * side vertices = corrects nothing (left) or everything (right), both at chance (0.5).
 */

const W = 400;
const H = 300;
const X0 = 50;
const X1 = 350;
const Y0 = 20; // AUC = 1
const Y1 = 260; // AUC = 0

const xOf = (b: number) => X0 + ((b + 1) / 2) * (X1 - X0);
const yOf = (auc: number) => Y1 - auc * (Y1 - Y0);

const TENDENCY_TEXT: Record<string, string> = {
  trusting: 'tends to over-trust agent output',
  balanced: 'balanced trust',
  skeptical: 'tends to over-correct agent output',
};

interface Props {
  profile: TrustProfile;
}

export default function TrustQuadrant({ profile }: Props) {
  const { discernmentThreshold: t, biasBand: band } = profile;
  const diamond = [
    [xOf(0), yOf(1)],
    [xOf(1), yOf(0.5)],
    [xOf(0), yOf(0)],
    [xOf(-1), yOf(0.5)],
  ]
    .map(([x, y]) => `${x},${y}`)
    .join(' ');

  // "Calibrated" zone: high discernment and |b| within band, clipped to the diamond.
  const calibrated = [
    [xOf(0), yOf(1)],
    [xOf(Math.min(band, 2 - 2 * t)), yOf(1 - Math.min(band, 2 - 2 * t) / 2)],
    [xOf(Math.min(band, 2 - 2 * t)), yOf(t)],
    [xOf(-Math.min(band, 2 - 2 * t)), yOf(t)],
    [xOf(-Math.min(band, 2 - 2 * t)), yOf(1 - Math.min(band, 2 - 2 * t) / 2)],
  ]
    .map(([x, y]) => `${x},${y}`)
    .join(' ');

  const px = xOf(Math.max(-1, Math.min(1, profile.biasIndex)));
  const py = yOf(Math.max(0, Math.min(1, profile.auc)));
  const verdict =
    profile.discernment === 'high'
      ? `High discernment · ${TENDENCY_TEXT[profile.tendency] ?? profile.tendency}`
      : `Low discernment · ${TENDENCY_TEXT[profile.tendency] ?? profile.tendency}`;

  const label = (x: number, y: number, text: string, anchor: 'start' | 'middle' | 'end' = 'middle') => (
    <text
      x={x}
      y={y}
      textAnchor={anchor}
      fontSize={9}
      fontFamily="Plus Jakarta Sans"
      fill="#6B7280"
      letterSpacing="1"
    >
      {text}
    </text>
  );

  return (
    <div>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        width="100%"
        style={{ display: 'block', maxWidth: 440, margin: '0 auto' }}
        role="img"
        aria-label={`Trust profile: ${verdict}. Discernment ${Math.round(profile.auc * 100)}%.`}
      >
        <title>Trust profile</title>

        {/* Reachable region */}
        <polygon points={diamond} fill="#F4F6F9" stroke="#E0EAF4" strokeWidth={1.5} />
        {/* Calibrated zone */}
        <polygon points={calibrated} fill="rgba(0,51,102,0.10)" stroke="none" />

        {/* Chance line and thresholds */}
        <line x1={xOf(-1)} y1={yOf(0.5)} x2={xOf(1)} y2={yOf(0.5)} stroke="#99BBDD" strokeDasharray="3 3" />
        <line x1={xOf(-1)} y1={yOf(t)} x2={xOf(1)} y2={yOf(t)} stroke="#E0EAF4" />
        <line x1={xOf(-band)} y1={Y0} x2={xOf(-band)} y2={Y1} stroke="#E0EAF4" />
        <line x1={xOf(band)} y1={Y0} x2={xOf(band)} y2={Y1} stroke="#E0EAF4" />

        {/* Region labels */}
        {label(xOf(0), yOf(t) - 8, 'CALIBRATED')}
        {label(xOf(-1) + 2, yOf(0.5) - 8, 'OVER-TRUSTING', 'start')}
        {label(xOf(1) - 2, yOf(0.5) - 8, 'OVER-SKEPTICAL', 'end')}
        {label(xOf(1) - 2, yOf(0.5) + 14, 'chance', 'end')}

        {/* Axes captions */}
        {label(xOf(0), H - 14, '← corrects too little · how often they correct · corrects too much →')}
        <text
          x={14}
          y={(Y0 + Y1) / 2}
          transform={`rotate(-90 14 ${(Y0 + Y1) / 2})`}
          textAnchor="middle"
          fontSize={9}
          fontFamily="Plus Jakarta Sans"
          fill="#6B7280"
          letterSpacing="1"
        >
          DISCERNMENT (AUC)
        </text>

        {/* Candidate */}
        <circle cx={px} cy={py} r={7} fill="#C8982A" stroke="#fff" strokeWidth={2} />
        <circle cx={px} cy={py} r={12} fill="none" stroke="#C8982A" strokeOpacity={0.35} />
      </svg>

      <p style={{ fontFamily: 'var(--fb)', fontSize: 13, fontWeight: 600, color: 'var(--primary)', marginTop: 12, textAlign: 'center' }}>
        {verdict}
      </p>
      <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)', lineHeight: 1.6, marginTop: 4, textAlign: 'center' }}>
        Caught {profile.hits} of {profile.faults} injected agent errors · questioned{' '}
        {profile.falseAlarms} of {profile.cleanResponses} unflagged responses
      </p>
    </div>
  );
}
