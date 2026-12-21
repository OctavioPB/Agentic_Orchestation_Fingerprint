'use client';

/**
 * Interview Companion guide (Sprint 20, F11, ADR-016).
 *
 * For the interviewer who runs the human round after the session: the same core questions
 * for every candidate, then a few follow-ups tied to moments in this session. Rationale
 * boxes are interviewer-only and may name the test design; the questions themselves never
 * do. Printable.
 *
 * Client component: reads the auth token from the cookie, like the candidate report.
 */

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { decodeTenantId, getTokenFromCookie } from '@/lib/auth';
import { getInterviewGuide } from '@/services/api';
import type { GuideQuestion, InterviewGuide } from '@/services/api';

const DIMENSION: Record<string, string> = {
  efficiency_ratio: 'Efficiency vs the AI alone',
  trust_calibration: 'Trust calibration',
  correction_velocity: 'Correction velocity',
  decomposition_score: 'Task decomposition',
  chaos_resilience: 'Chaos resilience',
  verification: 'Verification',
};

const body: React.CSSProperties = { fontFamily: 'var(--fb)', fontSize: 14, lineHeight: 1.6 };
const small: React.CSSProperties = { ...body, fontSize: 12, color: 'var(--mid)' };

function clock(sec: number | null | undefined): string | null {
  if (sec == null) return null;
  const s = Math.max(Math.round(sec), 0);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

function Question({ q }: { q: GuideQuestion }) {
  const at = clock(q.at_sec);
  return (
    <section style={{ borderTop: '1px solid var(--primary-10)', padding: '18px 0', breakInside: 'avoid' }}>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: 10, flexWrap: 'wrap' }}>
        <span style={{ ...body, fontSize: 12, fontWeight: 700, color: 'var(--gold)', letterSpacing: '1px' }}>{q.id}</span>
        <span style={{ ...small, textTransform: 'uppercase', letterSpacing: '1.5px', fontSize: 11 }}>
          {DIMENSION[q.dimension] ?? q.dimension}
        </span>
        {at && <span style={{ ...small, fontSize: 11 }}>· session clock {at}</span>}
      </div>
      <p style={{ fontFamily: 'var(--fd)', fontSize: 19, lineHeight: 1.4, color: 'var(--primary)', margin: '8px 0' }}>
        {q.ask}
      </p>
      {q.follow_ups.length > 0 && (
        <ul style={{ ...body, margin: '4px 0 8px', paddingLeft: 20 }}>
          {q.follow_ups.map((f) => (
            <li key={f}>
              <span style={{ color: 'var(--mid)' }}>Follow-up:</span> {f}
            </li>
          ))}
        </ul>
      )}
      {q.listen_for.length > 0 && (
        <div style={{ marginTop: 6 }}>
          <div style={{ ...small, fontWeight: 600, color: 'var(--dark)' }}>Listen for</div>
          <ul style={{ ...small, margin: '2px 0 0', paddingLeft: 20 }}>
            {q.listen_for.map((x) => (
              <li key={x}>{x}</li>
            ))}
          </ul>
        </div>
      )}
      {q.rationale && (
        <div
          style={{
            marginTop: 10,
            borderLeft: '3px solid var(--gold)',
            background: 'var(--primary-10)',
            borderRadius: '0 6px 6px 0',
            padding: '8px 12px',
          }}
        >
          <div style={{ ...small, fontWeight: 700, color: 'var(--dark)', fontSize: 11, letterSpacing: '1px', textTransform: 'uppercase' }}>
            Interviewer only. Do not read aloud.
          </div>
          <p style={{ ...small, color: 'var(--dark)', margin: '2px 0 0' }}>
            {q.rationale}
            {q.evidence_ids.length > 0 && (
              <span style={{ color: 'var(--mid)' }}> [{q.evidence_ids.join(', ')}]</span>
            )}
          </p>
        </div>
      )}
    </section>
  );
}

export default function InterviewGuidePage() {
  const params = useParams<{ sessionId: string }>();
  const [guide, setGuide] = useState<InterviewGuide | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const token = getTokenFromCookie();
    const tenant = token ? decodeTenantId(token) : null;
    if (!token || !tenant) {
      setError('Sign in to view this guide.');
      return;
    }
    getInterviewGuide(params.sessionId, token, tenant)
      .then(setGuide)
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

      {error && <p style={{ ...body, color: '#7A1E1E' }}>{error}</p>}

      {guide && (
        <article>
          <h1 style={{ fontFamily: 'var(--fd)', fontSize: 32, color: 'var(--primary)', margin: '8px 0 4px' }}>
            Interview guide
          </h1>
          <p style={small}>
            For the interviewer. Session {guide.session_id} · {guide.scenario_id}
          </p>
          <ul style={{ ...body, fontSize: 13, background: 'var(--primary-10)', borderRadius: 8, padding: '12px 16px 12px 32px', margin: '16px 0' }}>
            {guide.notes.map((n) => (
              <li key={n}>{n}</li>
            ))}
          </ul>

          <h2 style={{ fontFamily: 'var(--fd)', fontSize: 22, color: 'var(--primary)', margin: '28px 0 0' }}>
            Core questions
          </h2>
          <p style={{ ...small, margin: '2px 0 0' }}>Ask every candidate, in this order.</p>
          {guide.core.map((q) => (
            <Question key={q.id} q={q} />
          ))}

          <h2 style={{ fontFamily: 'var(--fd)', fontSize: 22, color: 'var(--primary)', margin: '28px 0 0' }}>
            Session follow-ups
          </h2>
          <p style={{ ...small, margin: '2px 0 0' }}>
            Moments from this session, in time order. Ask after the core questions; skip any already answered.
          </p>
          {guide.follow_ups.length === 0 ? (
            <p style={{ ...body, color: 'var(--mid)' }}>No session-specific follow-ups for this session.</p>
          ) : (
            guide.follow_ups.map((q) => <Question key={q.id} q={q} />)
          )}
          <p style={{ ...small, fontSize: 11, marginTop: 24 }}>{guide.version}</p>
        </article>
      )}
    </div>
  );
}
