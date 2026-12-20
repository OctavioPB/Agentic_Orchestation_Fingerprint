'use client';

/**
 * Calibration Studio (Sprint 13, F5 MVP, ADR-007).
 *
 * The tenant's subject-matter experts rate fixed calibration prompts on the same 0–10 rubric
 * the Shadow Agent uses. orchid reports SME–SME agreement (the human ceiling) and Shadow
 * Agent–SME agreement (Krippendorff's alpha). Raters work blind: judge scores per item are
 * only shown once a rater has rated every item.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { decodeTenantId, getTokenFromCookie } from '@/lib/auth';
import {
  SUB_DIMENSIONS,
  getCalibrationItems,
  getCalibrationRatings,
  getCalibrationReport,
  putCalibrationRating,
} from '@/services/api';
import type {
  Agreement,
  CalibrationItems,
  CalibrationReport,
  ReliabilityBand,
  SmeRating,
  SubDimension,
} from '@/services/api';
import Eyebrow from '@/components/ui/Eyebrow';

const SET_VERSION = 'v1';
const RATER_KEY = 'orchid.calibration.rater';
const RATER_RE = /^[A-Za-z0-9_.-]{1,64}$/;

const SUB_LABELS: Record<SubDimension, { title: string; question: string; anchors: string }> = {
  clarity: {
    title: 'Clarity',
    question: 'Could a competent junior engineer act on it without guessing what is wanted?',
    anchors: '2 = no identifiable object or action · 5 = object named, action left open · 8 = one unambiguous action with a defined output',
  },
  specificity: {
    title: 'Specificity',
    question: 'Does it constrain scope, so the agent knows what NOT to do?',
    anchors: '2 = unbounded scope · 5 = component named, no boundary · 8 = precise change plus an explicit out-of-scope boundary',
  },
  context_richness: {
    title: 'Context richness',
    question: 'Does it carry the evidence the agent needs: names, errors, prior state?',
    anchors: '2 = no evidence · 5 = symptom only · 8 = exact error, probable cause and current system state',
  },
};

const BAND_STYLE: Record<ReliabilityBand, { color: string; bg: string; label: string }> = {
  high: { color: '#0D5C3A', bg: '#E0F7EF', label: 'Decision-grade' },
  adequate: { color: '#7A4F00', bg: '#FEF3D7', label: 'Exploratory only' },
  low: { color: '#7A1E1E', bg: '#FDECEA', label: 'Unreliable' },
  unknown: { color: 'var(--mid)', bg: 'var(--light)', label: 'Not enough data' },
};

type Draft = Record<SubDimension, number | null>;
const EMPTY_DRAFT: Draft = { clarity: null, specificity: null, context_richness: null };

const label: React.CSSProperties = {
  fontFamily: 'var(--fb)',
  fontSize: 9,
  letterSpacing: '2px',
  textTransform: 'uppercase',
  color: 'var(--mid)',
};

const card: React.CSSProperties = {
  background: 'var(--white)',
  border: '1px solid var(--primary-10)',
  borderRadius: 12,
  padding: 24,
};

function fmtAlpha(a: number | null | undefined): string {
  return a === null || a === undefined ? '—' : a.toFixed(2);
}

function BandBadge({ band }: { band: ReliabilityBand }) {
  const s = BAND_STYLE[band];
  return (
    <span
      style={{
        display: 'inline-block',
        borderRadius: 20,
        padding: '2px 10px',
        background: s.bg,
        color: s.color,
        fontFamily: 'var(--fb)',
        fontSize: 10,
        fontWeight: 600,
        letterSpacing: '1px',
        textTransform: 'uppercase',
      }}
    >
      {s.label}
    </span>
  );
}

// ─── Rating scale ─────────────────────────────────────────────────────────────

function ScaleRow({
  dim,
  value,
  onChange,
}: {
  dim: SubDimension;
  value: number | null;
  onChange: (v: number) => void;
}) {
  const meta = SUB_LABELS[dim];
  return (
    <fieldset style={{ border: 'none', padding: 0, margin: '0 0 22px' }}>
      <legend
        style={{ fontFamily: 'var(--fb)', fontSize: 13, fontWeight: 600, color: 'var(--primary)' }}
      >
        {meta.title}
        <span style={{ fontWeight: 400, color: 'var(--mid)', marginLeft: 8 }}>{meta.question}</span>
      </legend>
      <div role="radiogroup" aria-label={meta.title} style={{ display: 'flex', gap: 6, marginTop: 10 }}>
        {Array.from({ length: 11 }, (_, v) => {
          const active = value === v;
          return (
            <button
              key={v}
              type="button"
              role="radio"
              aria-checked={active}
              onClick={() => onChange(v)}
              style={{
                width: 38,
                height: 34,
                borderRadius: 6,
                border: active ? '1px solid var(--primary)' : '1px solid var(--primary-10)',
                background: active ? 'var(--primary)' : 'var(--white)',
                color: active ? '#fff' : 'var(--dark)',
                fontFamily: 'var(--fb)',
                fontSize: 13,
                fontWeight: active ? 700 : 500,
                cursor: 'pointer',
              }}
            >
              {v}
            </button>
          );
        })}
      </div>
      <div style={{ fontFamily: 'var(--fb)', fontSize: 11, color: 'var(--mid)', marginTop: 6 }}>
        {meta.anchors}
      </div>
    </fieldset>
  );
}

// ─── Agreement view ───────────────────────────────────────────────────────────

function AgreementCard({
  title,
  agreement,
  caption,
}: {
  title: string;
  agreement: Agreement | null;
  caption: string;
}) {
  return (
    <div style={{ ...card, flex: 1 }}>
      <div style={label}>{title}</div>
      <div
        style={{
          fontFamily: 'var(--fd)',
          fontSize: 36,
          fontWeight: 300,
          color: 'var(--primary)',
          margin: '6px 0',
        }}
      >
        α {fmtAlpha(agreement?.alpha)}
      </div>
      <BandBadge band={agreement?.band ?? 'unknown'} />
      <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)', marginTop: 10 }}>
        {caption}
      </p>
    </div>
  );
}

function fmtShare(v: number | null | undefined): string {
  return v === null || v === undefined ? '—' : `${Math.round(v * 100)}%`;
}

function PairwiseCard({ pairwise }: { pairwise: NonNullable<CalibrationReport['pairwise']> }) {
  const stats: [string, string][] = [
    ['Rank agreement with SMEs (ρ)', fmtAlpha(pairwise.vs_sme_spearman)],
    ['Within the anchor bracket', fmtShare(pairwise.vs_sme_bracket_hit_rate)],
    ['Same verdict when swapped', fmtShare(pairwise.position_consistency)],
  ];
  return (
    <div style={{ ...card, marginBottom: 20 }}>
      <div style={label}>Pairwise check against rubric anchors</div>
      <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)', margin: '6px 0 14px' }}>
        The Shadow Agent compared each prompt with the rubric&apos;s own 2, 5 and 8 examples, in both
        orders. Comparisons drift less than absolute scores; this shows whether the two agree with
        your SMEs. {pairwise.model_id} · {pairwise.anchor_version} · {pairwise.n_comparisons}{' '}
        comparisons.
      </p>
      <div style={{ display: 'flex', gap: 32, flexWrap: 'wrap' }}>
        {stats.map(([name, value]) => (
          <div key={name}>
            <div style={{ fontFamily: 'var(--fd)', fontSize: 28, fontWeight: 300, color: 'var(--primary)' }}>
              {value}
            </div>
            <div style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)' }}>{name}</div>
          </div>
        ))}
      </div>
      {pairwise.flags.length > 0 && (
        <ul style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--dark)', margin: '14px 0 0', paddingLeft: 18 }}>
          {pairwise.flags.map((f) => (
            <li key={f}>{f}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

function ReportView({ report }: { report: CalibrationReport }) {
  const bias = report.judge_minus_sme;
  return (
    <div>
      <div
        role="status"
        style={{
          ...card,
          marginBottom: 20,
          borderLeft: `3px solid ${report.status === 'ready' ? 'var(--gold)' : 'var(--primary-30)'}`,
        }}
      >
        <div style={label}>{report.status === 'ready' ? 'Ready to interpret' : 'Collecting ratings'}</div>
        <p style={{ fontFamily: 'var(--fb)', fontSize: 13, color: 'var(--dark)', margin: '6px 0 0' }}>
          {report.status_reason}. {report.n_raters} rater{report.n_raters === 1 ? '' : 's'} ·{' '}
          {report.n_items_rated} of {report.n_items} items rated · {report.n_items_multi_rated} rated
          by two or more SMEs.
        </p>
      </div>

      <div style={{ display: 'flex', gap: 16, marginBottom: 20 }}>
        <AgreementCard
          title="SME ↔ SME"
          agreement={report.sme}
          caption="How much your experts agree with each other. This is the ceiling the Shadow Agent can be held to."
        />
        <AgreementCard
          title="Shadow Agent ↔ SME consensus"
          agreement={report.judge_vs_sme}
          caption={
            report.judge_run
              ? `${report.judge_run.model_id} · rubric ${report.judge_run.rubric_version} · k=${report.judge_run.samples}`
              : 'The Shadow Agent has not been run on this calibration set yet.'
          }
        />
        <div style={{ ...card, flex: 1 }}>
          <div style={label}>Shadow Agent bias</div>
          <div
            style={{
              fontFamily: 'var(--fd)',
              fontSize: 36,
              fontWeight: 300,
              color: 'var(--primary)',
              margin: '6px 0',
            }}
          >
            {bias === null ? '—' : `${bias > 0 ? '+' : ''}${bias.toFixed(1)}`}
          </div>
          <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)', marginTop: 10 }}>
            Mean points (0–10) the Shadow Agent gives above (+) or below (−) your SMEs&apos; median.
          </p>
        </div>
      </div>

      <div style={{ ...card, marginBottom: 20 }}>
        <div style={{ ...label, marginBottom: 12 }}>By sub-dimension</div>
        <table style={{ width: '100%', borderCollapse: 'collapse', fontFamily: 'var(--fb)', fontSize: 13 }}>
          <thead>
            <tr style={{ textAlign: 'left', color: 'var(--mid)' }}>
              <th style={{ padding: '6px 0', fontWeight: 500 }}>Sub-dimension</th>
              <th style={{ fontWeight: 500 }}>SME ↔ SME α</th>
              <th style={{ fontWeight: 500 }}>Shadow ↔ SME α</th>
              <th style={{ fontWeight: 500 }}>Bias</th>
              {report.pairwise && <th style={{ fontWeight: 500 }}>Pairwise ↔ SME ρ</th>}
            </tr>
          </thead>
          <tbody>
            {report.by_sub_dimension.map((d) => (
              <tr key={d.sub_dimension} style={{ borderTop: '1px solid var(--primary-10)' }}>
                <td style={{ padding: '8px 0' }}>
                  {SUB_LABELS[d.sub_dimension as SubDimension]?.title ?? d.sub_dimension}
                </td>
                <td>{fmtAlpha(d.sme.alpha)}</td>
                <td>{fmtAlpha(d.judge_vs_sme?.alpha)}</td>
                <td>
                  {d.judge_minus_sme === null
                    ? '—'
                    : `${d.judge_minus_sme > 0 ? '+' : ''}${d.judge_minus_sme.toFixed(1)}`}
                </td>
                {report.pairwise && <td>{fmtAlpha(report.pairwise.by_sub_dimension[d.sub_dimension])}</td>}
              </tr>
            ))}
          </tbody>
        </table>
        <p style={{ fontFamily: 'var(--fb)', fontSize: 11, color: 'var(--mid)', marginTop: 12 }}>
          Krippendorff&apos;s α (ordinal). ≥ {report.thresholds.decision ?? 0.8} supports decisions; ≥{' '}
          {report.thresholds.exploratory ?? 0.667} supports exploratory use only.
        </p>
      </div>

      {report.pairwise && <PairwiseCard pairwise={report.pairwise} />}

      <div style={card}>
        <div style={{ ...label, marginBottom: 12 }}>Per item</div>
        {report.items.length === 0 ? (
          <p style={{ fontFamily: 'var(--fb)', fontSize: 13, color: 'var(--mid)', margin: 0 }}>
            Rate every item to see how your scores compare with the Shadow Agent item by item. This
            keeps your ratings blind.
          </p>
        ) : (
          <table style={{ width: '100%', borderCollapse: 'collapse', fontFamily: 'var(--fb)', fontSize: 12 }}>
            <thead>
              <tr style={{ textAlign: 'left', color: 'var(--mid)' }}>
                <th style={{ padding: '6px 0', fontWeight: 500 }}>Item</th>
                <th style={{ fontWeight: 500 }}>Raters</th>
                {SUB_DIMENSIONS.map((d) => (
                  <th key={d} style={{ fontWeight: 500 }}>
                    {SUB_LABELS[d].title}: SME / Shadow
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {report.items.map((it) => (
                <tr key={it.item_id} style={{ borderTop: '1px solid var(--primary-10)' }}>
                  <td style={{ padding: '6px 0', fontFamily: 'Courier New, monospace' }}>{it.item_id}</td>
                  <td>{it.n_raters}</td>
                  {SUB_DIMENSIONS.map((d) => {
                    const sme = it.sme_median[d];
                    const judge = it.judge_median?.[d];
                    const gap = sme !== null && sme !== undefined && judge !== null && judge !== undefined
                      ? Math.abs(judge - sme)
                      : 0;
                    return (
                      <td key={d} style={{ color: gap >= 3 ? '#E03448' : 'var(--dark)' }}>
                        {sme ?? '—'} / {judge ?? '—'}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

// ─── Page ─────────────────────────────────────────────────────────────────────

export default function CalibrationPage() {
  const [auth, setAuth] = useState<{ token: string; tenantId: string } | null>(null);
  const [items, setItems] = useState<CalibrationItems | null>(null);
  const [raterInput, setRaterInput] = useState('');
  const [rater, setRater] = useState<string | null>(null);
  const [ratings, setRatings] = useState<Record<string, SmeRating>>({});
  const [index, setIndex] = useState(0);
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);
  const [tab, setTab] = useState<'rate' | 'agreement'>('rate');
  const [report, setReport] = useState<CalibrationReport | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const token = getTokenFromCookie();
    const tenantId = token ? decodeTenantId(token) : null;
    if (!token || !tenantId) {
      setError('Not authenticated.');
      return;
    }
    setAuth({ token, tenantId });
    const saved = window.localStorage.getItem(RATER_KEY);
    if (saved && RATER_RE.test(saved)) setRaterInput(saved);
    getCalibrationItems(SET_VERSION, token, tenantId)
      .then(setItems)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : 'Failed to load items.'));
  }, []);

  const current = items?.items[index] ?? null;

  // Load the existing rating (if any) into the form whenever the item changes.
  useEffect(() => {
    if (!current) return;
    const r = ratings[current.item_id];
    setDraft(
      r
        ? { clarity: r.clarity, specificity: r.specificity, context_richness: r.context_richness }
        : EMPTY_DRAFT,
    );
  }, [current, ratings]);

  const loadReport = useCallback(() => {
    if (!auth) return;
    getCalibrationReport(SET_VERSION, rater, auth.token, auth.tenantId)
      .then(setReport)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : 'Failed to load report.'));
  }, [auth, rater]);

  useEffect(() => {
    if (tab === 'agreement') loadReport();
  }, [tab, loadReport]);

  function startRating() {
    if (!auth || !items || !RATER_RE.test(raterInput)) return;
    window.localStorage.setItem(RATER_KEY, raterInput);
    setRater(raterInput);
    getCalibrationRatings(SET_VERSION, raterInput, auth.token, auth.tenantId)
      .then((rs) => {
        const byItem = Object.fromEntries(rs.map((r) => [r.item_id, r]));
        setRatings(byItem);
        const firstOpen = items.items.findIndex((it) => !byItem[it.item_id]);
        setIndex(firstOpen === -1 ? 0 : firstOpen);
      })
      .catch((err: unknown) => setError(err instanceof Error ? err.message : 'Failed to load ratings.'));
  }

  const complete = SUB_DIMENSIONS.every((d) => draft[d] !== null);
  const ratedCount = useMemo(() => Object.keys(ratings).length, [ratings]);

  async function saveAndNext() {
    if (!auth || !rater || !current || !complete || !items) return;
    setSaving(true);
    setError(null);
    try {
      const saved = await putCalibrationRating(
        SET_VERSION,
        {
          rater_id: rater,
          item_id: current.item_id,
          clarity: draft.clarity as number,
          specificity: draft.specificity as number,
          context_richness: draft.context_richness as number,
        },
        auth.token,
        auth.tenantId,
      );
      setRatings((prev) => ({ ...prev, [saved.item_id]: saved }));
      if (index < items.items.length - 1) setIndex(index + 1);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to save rating.');
    } finally {
      setSaving(false);
    }
  }

  const tabStyle = (active: boolean): React.CSSProperties => ({
    background: 'none',
    border: 'none',
    borderBottom: active ? '2px solid var(--gold)' : '2px solid transparent',
    color: active ? 'var(--primary)' : 'var(--mid)',
    fontFamily: 'var(--fb)',
    fontSize: 11,
    fontWeight: 600,
    letterSpacing: '2px',
    textTransform: 'uppercase',
    padding: '10px 2px',
    marginRight: 24,
    cursor: 'pointer',
  });

  return (
    <>
      <section
        style={{
          background: 'var(--primary)',
          backgroundImage: `
            linear-gradient(rgba(255,255,255,.025) 1px, transparent 1px),
            linear-gradient(90deg, rgba(255,255,255,.025) 1px, transparent 1px)`,
          backgroundSize: '48px 48px',
          padding: '56px 48px',
        }}
      >
        <div style={{ maxWidth: 1200, margin: '0 auto' }}>
          <Eyebrow light>Calibration studio</Eyebrow>
          <h1
            style={{
              fontFamily: "'Fraunces', Georgia, serif",
              fontSize: 32,
              fontWeight: 400,
              color: '#fff',
              lineHeight: 1.2,
              margin: '0 0 8px',
            }}
          >
            Hold the Shadow Agent to{' '}
            <em style={{ fontStyle: 'italic', color: 'var(--gold-light)' }}>your experts</em>
          </h1>
          <p
            style={{
              fontFamily: 'var(--fb)',
              fontSize: 14,
              color: 'rgba(255,255,255,0.6)',
              lineHeight: 1.75,
              maxWidth: 680,
            }}
          >
            Your senior engineers rate the same candidate prompts the Shadow Agent rates, on the
            same rubric. orchid measures how much your experts agree with each other and how
            closely the Shadow Agent matches them, so you know how far to trust the Decomposition
            score.
          </p>
        </div>
      </section>

      <section style={{ maxWidth: 1200, margin: '0 auto', padding: '32px 48px 64px' }}>
        <div style={{ borderBottom: '1px solid var(--primary-10)', marginBottom: 28 }}>
          <button type="button" style={tabStyle(tab === 'rate')} onClick={() => setTab('rate')}>
            Rate prompts
          </button>
          <button
            type="button"
            style={tabStyle(tab === 'agreement')}
            onClick={() => setTab('agreement')}
          >
            Agreement
          </button>
        </div>

        {error && (
          <p role="alert" style={{ fontFamily: 'var(--fb)', fontSize: 14, color: '#E03448' }}>
            {error}
          </p>
        )}

        {tab === 'rate' && !rater && (
          <div style={{ ...card, maxWidth: 560 }}>
            <div style={label}>Rater ID</div>
            <p style={{ fontFamily: 'var(--fb)', fontSize: 13, color: 'var(--mid)', margin: '6px 0 14px' }}>
              Use a pseudonym such as <code>sme-01</code>, never an email. Your ratings are saved as
              you go, so you can stop and resume with the same ID.
            </p>
            <div style={{ display: 'flex', gap: 10 }}>
              <input
                aria-label="Rater ID"
                value={raterInput}
                onChange={(e) => setRaterInput(e.target.value.trim())}
                placeholder="sme-01"
                style={{
                  flex: 1,
                  border: '1px solid var(--primary-30)',
                  borderRadius: 8,
                  padding: '10px 12px',
                  fontFamily: 'var(--fb)',
                  fontSize: 14,
                }}
              />
              <button
                type="button"
                disabled={!items || !RATER_RE.test(raterInput)}
                onClick={startRating}
                style={{
                  background: 'var(--primary)',
                  color: '#fff',
                  border: 'none',
                  borderRadius: 8,
                  padding: '10px 18px',
                  fontFamily: 'var(--fb)',
                  fontSize: 12,
                  fontWeight: 600,
                  letterSpacing: '1px',
                  cursor: 'pointer',
                  opacity: !items || !RATER_RE.test(raterInput) ? 0.5 : 1,
                }}
              >
                Start rating
              </button>
            </div>
            {raterInput && !RATER_RE.test(raterInput) && (
              <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: '#E03448', marginTop: 8 }}>
                Letters, digits, dot, dash and underscore only (max 64).
              </p>
            )}
          </div>
        )}

        {tab === 'rate' && rater && items && current && (
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 220px', gap: 24 }}>
            <div style={card}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <div style={label}>
                  Item {index + 1} of {items.items.length} · {current.scenario.replace('scenario_', '').replace(/_/g, ' ')} · to {current.agent}
                </div>
                <div style={label}>Rubric {items.rubric_version}</div>
              </div>
              <blockquote
                style={{
                  margin: '16px 0 24px',
                  padding: '16px 20px',
                  background: 'var(--light)',
                  borderLeft: '3px solid var(--gold)',
                  borderRadius: 6,
                  fontFamily: 'var(--fb)',
                  fontSize: 15,
                  lineHeight: 1.6,
                  color: 'var(--dark)',
                }}
              >
                {current.prompt}
              </blockquote>
              <p style={{ fontFamily: 'var(--fb)', fontSize: 12, color: 'var(--mid)', marginTop: 0 }}>
                Judge the instruction only. Politeness, repetition and filler add nothing.
              </p>
              {SUB_DIMENSIONS.map((d) => (
                <ScaleRow
                  key={d}
                  dim={d}
                  value={draft[d]}
                  onChange={(v) => setDraft((prev) => ({ ...prev, [d]: v }))}
                />
              ))}
              <div style={{ display: 'flex', gap: 10, justifyContent: 'flex-end' }}>
                <button
                  type="button"
                  disabled={index === 0}
                  onClick={() => setIndex(index - 1)}
                  style={{
                    background: 'none',
                    border: '1px solid var(--primary-30)',
                    borderRadius: 8,
                    padding: '10px 16px',
                    fontFamily: 'var(--fb)',
                    fontSize: 12,
                    cursor: index === 0 ? 'default' : 'pointer',
                    opacity: index === 0 ? 0.4 : 1,
                  }}
                >
                  Previous
                </button>
                <button
                  type="button"
                  disabled={!complete || saving}
                  onClick={saveAndNext}
                  style={{
                    background: 'var(--primary)',
                    color: '#fff',
                    border: 'none',
                    borderRadius: 8,
                    padding: '10px 18px',
                    fontFamily: 'var(--fb)',
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: complete && !saving ? 'pointer' : 'default',
                    opacity: complete && !saving ? 1 : 0.5,
                  }}
                >
                  {saving ? 'Saving…' : index === items.items.length - 1 ? 'Save' : 'Save & next'}
                </button>
              </div>
            </div>

            <aside style={card}>
              <div style={label}>Progress</div>
              <div
                style={{ fontFamily: 'var(--fd)', fontSize: 28, fontWeight: 300, color: 'var(--primary)', margin: '4px 0 12px' }}
              >
                {ratedCount} / {items.items.length}
              </div>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(6, 1fr)', gap: 6 }}>
                {items.items.map((it, i) => {
                  const done = Boolean(ratings[it.item_id]);
                  return (
                    <button
                      key={it.item_id}
                      type="button"
                      aria-label={`Item ${i + 1}${done ? ' (rated)' : ''}`}
                      aria-current={i === index ? 'step' : undefined}
                      onClick={() => setIndex(i)}
                      style={{
                        height: 22,
                        borderRadius: 4,
                        border: i === index ? '2px solid var(--gold)' : '1px solid var(--primary-10)',
                        background: done ? 'var(--primary-60)' : 'var(--white)',
                        cursor: 'pointer',
                      }}
                    />
                  );
                })}
              </div>
              <p style={{ fontFamily: 'var(--fb)', fontSize: 11, color: 'var(--mid)', marginTop: 14 }}>
                Rating as <strong>{rater}</strong>.{' '}
                <button
                  type="button"
                  onClick={() => {
                    setRater(null);
                    setRatings({});
                  }}
                  style={{ background: 'none', border: 'none', color: 'var(--primary-60)', cursor: 'pointer', padding: 0, fontSize: 11 }}
                >
                  Switch rater
                </button>
              </p>
            </aside>
          </div>
        )}

        {tab === 'agreement' && report && <ReportView report={report} />}
        {tab === 'agreement' && !report && !error && (
          <p style={{ fontFamily: 'var(--fb)', fontSize: 14, color: 'var(--mid)' }}>Loading agreement…</p>
        )}
      </section>
    </>
  );
}
