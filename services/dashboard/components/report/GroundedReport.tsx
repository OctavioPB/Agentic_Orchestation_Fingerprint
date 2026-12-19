/**
 * Narrative report with its evidence (Sprint 19, ADR-015).
 *
 * Every sentence in a grounded report ends with the evidence ids it relies on. They are
 * rendered as small chips whose tooltip shows the evidence, and the evidence list sits
 * under the report. Reports assembled before Sprint 19 have no grounding and are shown
 * as plain text with a note.
 */
import type { CSSProperties, ReactNode } from 'react';
import type { EvidenceItem, ReportGrounding } from '@/services/api';

const CITE_RE = /\[(E\d+(?:\s*,\s*E\d+)*)\]/g;

const RULE_LABELS: Record<string, string> = {
  uncited: 'cited no evidence',
  unknown_evidence: 'cited evidence that does not exist',
  unsupported_number: 'stated a figure the evidence does not contain',
  protected_attribute: 'mentioned a protected attribute',
  personality_judgement: 'judged personality',
  hiring_recommendation: 'made a hiring recommendation',
  code_quality: 'judged code quality',
  not_entailed: 'was not supported by its evidence (second review)',
};

function clock(sec: number | null | undefined): string | null {
  if (sec == null) return null;
  const s = Math.max(Math.round(sec), 0);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/** The report body without the appended "### Evidence" list (rendered separately). */
function bodyOf(markdown: string): string {
  const cut = markdown.search(/\n#{1,6}\s+Evidence\s*\n/);
  return (cut >= 0 ? markdown.slice(0, cut) : markdown).trim();
}

const chip: CSSProperties = {
  display: 'inline-block',
  fontFamily: 'var(--fb)',
  fontSize: 10,
  fontWeight: 600,
  lineHeight: '15px',
  padding: '0 5px',
  margin: '0 1px',
  borderRadius: 4,
  background: 'var(--primary-10)',
  color: 'var(--primary)',
  verticalAlign: 'super',
  cursor: 'help',
};

function withCitations(text: string, byId: Map<string, EvidenceItem>): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  for (const m of text.matchAll(CITE_RE)) {
    const at = m.index ?? 0;
    out.push(text.slice(last, at));
    m[1].split(',').forEach((raw) => {
      const id = raw.trim();
      const item = byId.get(id);
      const when = clock(item?.at_sec);
      out.push(
        <span
          key={`${at}-${id}`}
          style={chip}
          title={item ? `${when ? `${when} · ` : ''}${item.label}` : 'Evidence not found'}
        >
          {id}
        </span>,
      );
    });
    last = at + m[0].length;
  }
  out.push(text.slice(last));
  return out;
}

function Line({ text, byId }: { text: string; byId: Map<string, EvidenceItem> }) {
  const heading = /^(#{1,6})\s+(.*)$/.exec(text);
  if (heading) {
    return (
      <div
        style={{
          fontFamily: 'var(--fb)',
          fontSize: heading[1].length <= 2 ? 15 : 13,
          fontWeight: 600,
          color: 'var(--dark)',
          margin: '18px 0 6px',
        }}
      >
        {heading[2]}
      </div>
    );
  }
  const bullet = /^\s*(?:[-*+]|\d+[.)])\s+(.*)$/.exec(text);
  if (bullet) {
    return (
      <div style={{ display: 'flex', gap: 8, margin: '4px 0' }}>
        <span style={{ color: 'var(--gold)' }}>•</span>
        <span>{withCitations(bullet[1], byId)}</span>
      </div>
    );
  }
  if (!text.trim()) return <div style={{ height: 8 }} />;
  return <p style={{ margin: '6px 0' }}>{withCitations(text, byId)}</p>;
}

function StatusNote({ grounding }: { grounding: ReportGrounding | null | undefined }) {
  const box: CSSProperties = {
    fontFamily: 'var(--fb)',
    fontSize: 12,
    lineHeight: 1.6,
    color: 'var(--mid)',
    background: 'var(--primary-10)',
    borderRadius: 8,
    padding: '10px 14px',
    marginBottom: 18,
  };
  if (!grounding) {
    return (
      <div style={box}>
        This report is not tied to session evidence: it predates the evidence check, or it was
        not regenerated when the session was re-scored offline.
      </div>
    );
  }
  const counts = new Map<string, number>();
  grounding.removed.forEach((r) => counts.set(r.rule, (counts.get(r.rule) ?? 0) + 1));
  const reasons = [...counts.entries()]
    .map(([rule, n]) => `${n} ${RULE_LABELS[rule] ?? rule}`)
    .join('; ');
  if (grounding.status === 'fallback') {
    return (
      <div style={box}>
        <strong style={{ color: 'var(--dark)' }}>Narrative withheld.</strong> Too many of its
        statements failed the evidence check, so this summary is built from the session
        evidence alone.{reasons ? ` Removed: ${reasons}.` : ''}
      </div>
    );
  }
  return (
    <div style={box}>
      <strong style={{ color: 'var(--dark)' }}>Every statement cites session evidence.</strong>{' '}
      {grounding.claims_kept} of {grounding.claims_total} statements kept
      {reasons ? `; removed statements: ${reasons}` : ''}.
      {grounding.reviewer === 'applied' ? ' A second model also checked each statement.' : ''}
    </div>
  );
}

export default function GroundedReport({
  markdown,
  grounding,
}: {
  markdown: string;
  grounding?: ReportGrounding | null;
}) {
  const evidence = grounding?.evidence ?? [];
  const byId = new Map(evidence.map((e) => [e.id, e]));
  const lines = (grounding ? bodyOf(markdown) : markdown).split('\n');
  return (
    <div>
      <StatusNote grounding={grounding} />
      <div style={{ fontFamily: 'var(--fb)', fontSize: 14, color: '#374151', lineHeight: 1.75 }}>
        {lines.map((text, i) => (
          <Line key={i} text={text} byId={byId} />
        ))}
      </div>
      {evidence.length > 0 && (
        <div style={{ marginTop: 22, borderTop: '1px solid var(--primary-10)', paddingTop: 14 }}>
          <div
            style={{
              fontFamily: 'var(--fb)',
              fontSize: 9,
              letterSpacing: '4px',
              textTransform: 'uppercase',
              color: 'var(--gold)',
              marginBottom: 10,
            }}
          >
            Evidence
          </div>
          <ol style={{ listStyle: 'none', margin: 0, padding: 0 }}>
            {evidence.map((e) => (
              <li
                key={e.id}
                style={{
                  display: 'grid',
                  gridTemplateColumns: '40px 48px 1fr',
                  gap: 8,
                  fontFamily: 'var(--fb)',
                  fontSize: 12,
                  color: 'var(--mid)',
                  padding: '3px 0',
                }}
              >
                <span style={{ ...chip, verticalAlign: 'baseline', textAlign: 'center' }}>
                  {e.id}
                </span>
                <span>{clock(e.at_sec) ?? ''}</span>
                <span style={{ color: 'var(--dark)' }}>{e.label}</span>
              </li>
            ))}
          </ol>
        </div>
      )}
    </div>
  );
}
