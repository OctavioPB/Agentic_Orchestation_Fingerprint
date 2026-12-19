# ADR-016: Interview Companion: a structured follow-up guide built from session evidence

**Status**: Accepted
**Date**: 2026-12-18

## Context

Many teams now run a human interview after a technical assessment, and some already let candidates use AI in the interview itself. The research roadmap (feature F11) proposes that orchid feed that round instead of competing with it. The interviewer should get questions about what the candidate actually did in the session.

Doing this has four risks.

- **CLAUDE.md Rule 2.** The Shadow Agent is read-only during a session. A companion that prompted the interviewer live would put orchid inside an active assessment.
- **Fairness.** Unstructured interviews, where each candidate gets different questions, are less reliable and more open to bias than structured ones. Purely session-specific questions would make every interview different.
- **Test exposure.** Some sub-agent replies contain scripted errors (ADR-005), and the chaos fault is injected on purpose. If a question says so ("DELTA's reply at 10:00 was wrong, why didn't you notice?"), candidates learn the scenario, and it leaks to the next ones.
- **Decisions.** orchid surfaces signals and never recommends a hiring decision (CLAUDE.md §10).

Sprint 19 built a numbered evidence catalogue for the grounded report, but the fingerprint stored only the items the report cites. A guide needs every item, including the scripted errors that the report did not mention.

## Decision

1. **Built after the session, from the stored fingerprint.** `GET /sessions/{id}/interview-guide` (tenant-scoped, 404 for other tenants) calls `services/evaluator/interview_guide.py`. Nothing runs during a session, and nothing reaches the candidate or the sub-agents.
2. **Deterministic, no LLM** (`interview-guide-1`). The same fingerprint always gives the same guide (apart from `generated_at`). There is no API cost, and there is no generated text that would need grounding.
3. **Structured core.** Six core questions are asked of every candidate in the same order, one per dimension. Each comes with one follow-up and "listen for" notes.
4. **Bounded follow-ups.** At most four session follow-ups (`MAX_PROBES`) are chosen by fixed rules, in this priority order:
   1. A scripted error that went unchallenged (at most two).
   2. The injected fault, together with the first action after it.
   3. Where the incident stood at the end (all outcome checks in one question).
   4. A scripted error the candidate caught (the earliest one).
   5. Fewer than half of agent replies, or of the candidate's own changes, checked before moving on (at least two of them).
   6. At least two corrections of replies that were fine.

   The selected follow-ups are then shown in session-time order. Each one cites the evidence ids (`E#`) that triggered it.
5. **Spoken text never reveals the design.** Questions and follow-ups are neutral ("About 10 minutes in, DELTA replied to you. What did you do with that reply…?"). A banned-vocabulary pattern (`SPOKEN_BANNED_RE`: scripted, fault, error, wrong, injected, chaos, planted, score…) is enforced by tests. Only an interviewer-only rationale, marked "do not read aloud", names what happened, and it tells the interviewer to ask neutrally.
6. **No loaded terms.** All guide text must pass the `loaded-terms-1` lexicon from report grounding. To make that possible, `report_grounding.loaded_term_rule()` is now public. "Listen for" points describe what to note, not a pass mark.
7. **The full evidence catalogue is stored.** `OrchestraFingerprint.evidence` and `evidence_version` hold every item. Fault and correction items gain a structured `agent` fact, so the guide does not have to parse labels. The catalogue is rebuilt from the events on every assembly, so it survives an offline re-score even when the report is not regenerated. `report_grounding.evidence` still holds only the cited items.
8. **Dashboard:** `/sessions/{id}/interview-guide` is a printable page linked from the session header, with the rationale in boxes visibly marked "Interviewer only".

## Consequences

- Interviewers get specific, comparable questions without orchid taking part in the live round. Rule 2 and §10 hold.
- Every candidate shares the core questions. Follow-ups vary by design, but within published rules and a fixed cap.
- Sessions assembled before Sprint 20 have no catalogue. They get the core questions and a note explaining why there are no follow-ups.
- The guide depends on the interviewer not reading the rationale aloud. The UI and the markdown mark it, but orchid cannot enforce it.
- Changing the questions or the selection rules requires a new `INTERVIEW_GUIDE_VERSION`.
- **Not done:**
  - live companion mode (ruled out by Rule 2);
  - LLM-personalised questions (would need grounding, and would cost money);
  - a structured rating form for interviewer answers (that would be the start of a decision instrument and needs its own validity work);
  - localisation of the questions.
