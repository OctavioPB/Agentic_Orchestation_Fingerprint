'use client';

/**
 * Candidate development report (Sprint 15, F7, ADR-010).
 *
 * The feedback the employer can release to the candidate: per-dimension observation and one
 * suggestion, fixed-threshold bands, no scores, no comparison with others and no hiring
 * signal. Printable, so it can be sent as a PDF.
 */

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { decodeTenantId, getTokenFromCookie } from '@/lib/auth';
import { getCandidateReport } from '@/services/api';
import type { CandidateReport } from '@/services/api';

const BAND: Record<string, { label: string; color: string; bg: string }> = {
  strength: { label: 'Strength', color: '#0D5C3A', bg: '#E0F7EF' },
  on_track: { label: 'On track', color: '#003366', bg: '#E6EEF7' },
  focus_area: { label: 'Focus area', color: '#7A4F00', bg: '#FEF3D7' },
  not_assessed: { label: 'Not enough evidence', color: 'var(--mid)', bg: 'var(--light)' },
};

const body: React.CSSProperties = { fontFamily: 'var(--fb)', fontSize: 14, lineHeight: 1.6 };

export default function CandidateReportPage() {
  const params = useParams<{ sessionId: string }>();
  const [report, setReport] = useState<CandidateReport | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const token = getTokenFromCookie();
    const tenant = token ? decodeTenantId(token) : null;
    if (!token || !tenant) {
      setError('Sign in to view this report.');
      return;
    }
    getCandidateReport(params.sessionId, token, tenant)
      .then(setReport)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : String(e)));
  }, [params.sessionId]);

  return (
    <div style={{ maxWidth: 820, margin: '0 auto', padding: '32px 16px' }}>
      <div data-no-print style={{ display: 'flex', justifyContent: 'space-between', gap: 12, marginBottom: 16 }}>
        <Link href={`/sessions/${params.sessionId}`} style={{ ...body, color: 'var(--primary-60)' }}>
          ← Back to fingerprint
        </Link>
        <button
          onClick={() => window.print()}
          style={{ ...body, fontSize: 13, fontWeight: 600, background: 'var(--primary)', color: '#fff', border: 'none', borderRadius: 8, padding: '8px 16px', cursor: 'pointer' }}
        >
          Print / PDF
        </button>
      </div>
      <p data-no-print style={{ ...body, fontSize: 12, color: 'var(--mid)' }}>
        Candidate-facing feedback. Review it before release; it contains no scores or hiring signal.
      </p>

      {error && <p style={{ ...body, color: '#7A1E1E' }}>{error}</p>}

      {report && (
        <article>
          <h1 style={{ fontFamily: 'var(--fd)', fontSize: 32, color: 'var(--primary)', margin: '8px 0' }}>
            Your assessment feedback
          </h1>
          {report.approach && <p style={{ ...body, color: 'var(--mid)' }}>{report.approach}</p>}
          {report.dimensions.map((d) => {
            const band = BAND[d.band];
            return (
              <section key={d.dimension} style={{ borderTop: '1px solid var(--primary-10)', padding: '18px 0' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
                  <h2 style={{ fontFamily: 'var(--fd)', fontSize: 20, color: 'var(--primary)', margin: 0 }}>{d.title}</h2>
                  <span style={{ ...body, fontSize: 12, fontWeight: 600, color: band.color, background: band.bg, borderRadius: 999, padding: '2px 12px' }}>
                    {band.label}
                  </span>
                </div>
                <p style={{ ...body, fontStyle: 'italic', color: 'var(--mid)', margin: '6px 0' }}>{d.what_it_measures}</p>
                <p style={{ ...body, margin: '6px 0' }}>{d.observation}</p>
                <p style={{ ...body, margin: '6px 0' }}>
                  <strong style={{ color: 'var(--gold)' }}>Try next time:</strong> {d.suggestion}
                </p>
              </section>
            );
          })}
          <section style={{ borderTop: '1px solid var(--primary-10)', paddingTop: 18 }}>
            <h2 style={{ fontFamily: 'var(--fd)', fontSize: 18, color: 'var(--primary)' }}>About this report</h2>
            <ul style={{ ...body, fontSize: 13, color: 'var(--mid)' }}>
              {report.about.map((a) => (
                <li key={a}>{a}</li>
              ))}
            </ul>
            <p style={{ ...body, fontSize: 11, color: 'var(--mid)' }}>{report.version}</p>
          </section>
        </article>
      )}
    </div>
  );
}
