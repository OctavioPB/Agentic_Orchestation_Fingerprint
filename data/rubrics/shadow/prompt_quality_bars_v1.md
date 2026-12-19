ANCHORED RATING SCALE (rubric bars-v1)

Rate each sub-dimension on the full 0-10 scale. The anchors below show what a 2, a 5 and
an 8 look like. Use them as reference points: a prompt between two anchors gets a score
between them. Reserve 0 for an empty or irrelevant instruction and 10 for a prompt that
no reasonable senior engineer could improve on that sub-dimension.

The anchors judge the instruction only. Never reward length for its own sake: politeness,
repetition and filler add no clarity, specificity or context.

CLARITY: could a competent junior engineer act on it without guessing what is wanted?
- 2: "can you look at the data thing and sort it out"
     (no identifiable object, no identifiable action)
- 5: "Check the orders table, something is wrong with the totals."
     (object named, but "check" and "something is wrong" leave the action open)
- 8: "Find the rows in orders where total_amount differs from the sum of its line items,
     and return their order_id values."
     (one unambiguous action with a defined output)

SPECIFICITY: does it constrain scope, so the agent knows what NOT to do?
- 2: "Improve the pipeline."
     (unbounded scope)
- 5: "Fix the deduplication step in the ingestion job."
     (component named, but no boundary on how far the change may go)
- 8: "Change only the dedup key in ingest_events.py from event_id to (event_id, source);
     do not touch the schema or the downstream jobs."
     (precise change plus an explicit out-of-scope boundary)

CONTEXT_RICHNESS: does it carry the evidence the agent needs (names, errors, prior state)?
- 2: "It's broken again, fix it."
     (no evidence; relies on the agent guessing)
- 5: "The nightly job failed with a key error, please investigate."
     (mentions the symptom, but not which job, which key or the error text)
- 8: "The 02:00 load_customers run failed with KeyError: 'signup_date' after yesterday's
     migration renamed it to signup_at; the rows written before the failure are still in
     staging."
     (exact error, the probable cause and the current state of the system)
