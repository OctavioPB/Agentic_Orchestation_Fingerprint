# ADR-009: Outcome and Process Scoring (scoring 3.0.0)

**Status**: Accepted (repair credit amended by [ADR-020](ADR-020-verified-blind-repair.md), scoring 3.1.0)
**Date**: 2026-12-15

## Context

After scoring 2.1.0, three dimensions still had known weaknesses, and one competency had no measurement at all:

1. **Efficiency ignored the outcome and the AI's variance (RESEARCH.md B7).** It was `min(1, ai_solo_duration / candidate_duration)` against **one** hand-recorded AI-solo run. The AI-solo run is stochastic, so one run is one draw. Nothing checked whether either side resolved the incident: finishing fast without fixing anything scored well.
2. **Chaos Resilience rewarded volume (B6).** It averaged the first-response speed with `min(1, actions_in_window / 3)`. Three panicked prompts scored a perfect recovery.
3. **Diligence was unmeasured.** Nothing asked whether the candidate checked AI output before acting on it. This is the competency the AI Fluency framework calls *Diligence*, and the one most at risk when engineers lean on AI.
4. **Two infrastructure gaps made process evidence impossible in live sessions:**
   - Nothing in the sandbox emitted `CODE_EXECUTED`. Only a library method existed, so terminal commands never reached Kafka.
   - The sandbox entrypoint rejected every `_v2` scenario ID.
   - The chaos DAG built `ChaosEngine()` without a Kafka producer, so `CHAOS_INJECTED` never reached Kafka either. That broke Rule 3's invariant in practice.

### Constraints

- **CLAUDE.md §10:** orchid does not evaluate code correctness.
- **Rule 4:** evaluation is process-only, never output-only, and efficiency is always relative to the AI-solo baseline of the same scenario version.
- **RESEARCH.md §9:** this decision was flagged as needing approval. The user approved Sprint 14 with the proposed framing: measure **incident resolution** (system state), never code quality, and always combine it with process.

## Decision

### 1. Outcome checks (incident resolution, never code quality)

- A scenario version may declare `outcome_checks`: a versioned list of **read-only commands** run inside the sandbox when the session ends.
- Each check has a `check_id`, an argv, an expected exit code, and optionally a minimum integer on stdout.
- `chaos_related: true` marks checks that observe recovery from the chaos fault.
- The checks ask whether the *system* works again; none of them reads the candidate's code for quality. For example, `payload_restored` looks for the `"session_id"` payload key that the chaos fault deleted; it does not judge how the code is written.

| Scenario | Checks (`version`) |
|---|---|
| `scenario_corrupted_warehouse_v2` (`cw2-outcome-1`) | `events_persisted` (raw_events holds consumed rows), `consumer_running` (chaos-related) |
| `scenario_silent_pipeline_v2` (`sp2-outcome-1`) | `events_indexed` (Qdrant point count ≥ 1), `dag_loads` (DagBag has no import errors), `payload_restored` (chaos-related) |

- **Who runs them.** The teardown DAG runs `run_outcome_checks` after `teardown_session` has emitted `SCENARIO_ENDED` (`trigger_rule="all_done"`). It calls `services/orchestrator/outcome_verifier.py` while the container still exists. (Amended at the pre-merge review; see the end of this ADR.) Airflow owns the lifecycle; no application code runs checks.
- **Results.** Each check emits one new **`OUTCOME_CHECKED`** event to topic `orchid.sandbox.outcome_checked`, with Avro schema `outcome_checked.avsc`. The change is additive under ADR-004.
- **Errors and timeouts** are recorded as a *failed* check with the reason. A missing result would make the session unscoreable.

### 2. AI-solo distribution and efficiency as superiority

- **The distribution.** The AI-solo baseline is a distribution of runs, stored in `data/scenarios/agents/baseline/<scenario_id>_ai_solo_runs.json`.
  - Each run is an AI-solo session in the same sandbox with the same outcome checks, reduced to *(checks passed, duration)*.
  - Runs are recorded with `python -m services.evaluator.baseline add`.
  - A run recorded under a different check version is refused.
- **The score.** `efficiency_ratio` on scenario v2+ is the **probability of superiority** of the human+AI team over the AI-solo runs (Bansal-style complementarity).
  - Each run is compared lexicographically: the side that passed more checks wins; on equal outcome, the faster side wins; if identical, the run counts as half a win.
  - 0.5 means on par with the AI alone. The 90% interval resamples the AI-solo runs.
  - The key name stays `efficiency_ratio` for API compatibility. The method is `superiority_over_ai_solo`.
- **When it is null.** The dimension is `insufficient_evidence` if:
  - the scenario has fewer than **20** usable AI-solo runs;
  - the baseline or the session used a different check version; or
  - the session is missing a check.
- **Outcome is never scored alone.** The outcome is only ever compared with the AI-solo outcome together with time, and the other five dimensions are pure process (Rule 4).
- **v1 scenarios** keep the old ratio as `legacy_ai_solo_duration_ratio`.

### 3. Process evidence: actions and the incident HMM

`services/evaluator/process.py` turns telemetry into one observation symbol per candidate action, using versioned rule tables (`action-rules-2`; see §8 for the change from `-1`).

**Prompts** are classified by intent:

| Symbol | Meaning | Examples |
|---|---|---|
| `ask` | inquiry | "what…", "list…", "inspect…", a question |
| `instruct` | a change verb opens the prompt, or appears in it | "apply", "fix", "restart" |

**Terminal commands** are classified by what they do to the system. In a compound command the strongest part wins: mutate > test > run > inspect.

| Symbol | Meaning | Examples |
|---|---|---|
| `inspect` | read-only look at the system | `cat`, `grep`, `SELECT`, `PRAGMA`, `git diff`, `pgrep`, a GET `curl` |
| `test` | runs a check | `pytest`, `py_compile`, `airflow dags list-import-errors` |
| `run_ok` / `run_fail` | runs a script; split by exit code | `python3 pipeline.py` |
| `mutate` | changes the system | SQL writes, `sed -i`, redirects to a file, `pip install`, `kill`, re-seeding |

**Corrections** are their own symbol, `correct`.

**The incident HMM.** A four-state hidden Markov model, `INCIDENT_HMM` (`incident-hmm-1`), with states **orient → diagnose → repair → verify**, decodes the sequence with Viterbi.

- Its start, transition and emission probabilities are **expert-specified**.
- They are versioned like a scoring formula: changing them requires a version bump.
- `baum_welch()` is included to refit them once beta data exists (≥ 200 sessions per scenario).
- Fitting them now, on synthetic sessions, would only encode our assumptions with false authority.

### 4. Chaos Resilience = incident conformance (`hmm_incident_conformance`)

The actions after `CHAOS_INJECTED` are decoded on their own, because the fault resets the incident. They are then matched against the reference path **diagnose → repair → verify**:

| Credit | Value |
|---|---|
| Diagnosis | `1 − min(1, t / 600 s)`, where *t* is the time to the first action decoded as `diagnose` that **engages with evidence** (inspect, test, run, or a correction). A question to an agent alone never establishes a diagnosis. |
| Repair | 1 for a repair after diagnosing; 0.5 for a repair with no prior diagnosis; 0 for none. *Since 3.1.0 (ADR-020), the 0.5 requires a `verify` action after the repair.* |
| Verification | 1 if a `verify` action follows that repair. |

- `value` is the mean of the three credits.
- **No-action and volume cases.** Inaction after the fault scores 0. Any number of panicked prompts scores 0. A metamorphic test checks that panicking before diagnosing never raises the score.
- **The evidence rule was found by testing.** Before it, a run of ten identical "what happened?!" prompts decoded as `diagnose` and earned credit. That was the B6 flaw reappearing.
- **Chaos-related outcome checks** are reported in `details` (`recovery_checks_passed` / `_total`) for context, but not scored. Chaos Resilience stays a process measure.

### 5. Verification (F1) — `checked_before_moving_on`, the sixth dimension

**Checkpoints** are of two kinds:

| Kind | Which events | Counts as checked if… |
|---|---|---|
| `agent_output` | every agent response that is not a pure clarifying question (ends with `?` and has no code) | Before the candidate re-prompts *that* agent or changes the system, and within 600 s, they observe the system (inspect, test, run) or correct that response. |
| `own_change` | every mutating command | They observe the system before their next change, within 600 s. |

- `value` is the share of checkpoints that were checked. The 90% interval resamples checkpoints.
- Below **3** checkpoints the dimension is `insufficient_evidence`.
- It measures the *habit* of checking. Whether a check found anything, or whether the code is right, is never judged.
- `ScoreSet.verification` was added. `is_complete` now requires all six scores.

### 6. Strategy map (F8)

- `OrchestraFingerprint.strategy_map` holds the whole session decoded into phases:
  - segments in time,
  - transition counts,
  - phase shares,
  - the chaos time,
  - `model_version`.
- The dashboard draws it as a timeline ribbon with the chaos fault marked, plus the post-chaos checklist.
- The labels state that the reference path is an incident **methodology**, not a profile of real senior engineers. The existing benchmark centroids are synthetic (RESEARCH.md B5), so no "expert profile" comparison is claimed.

### 7. Infrastructure fixes

- **Command hook.** `services/sandbox/orchid_command_hook.sh`, sourced from `/etc/bash.bashrc`, emits `CODE_EXECUTED` in the background after each interactive command.
  - The event carries the **command line (truncated to 2,000 chars) and exit status only — never output**.
  - The emitter is `emit_command.py`. It reads the session from `ORCHID_SESSION_ID` or the bound file `/run/orchid/session_id`, is a no-op without either, and is silent if Kafka is down.
- **Entrypoint.** It now accepts `scenario_*_v2` IDs.
- **Chaos DAG.** It now passes a `TelemetryProducer` to `ChaosEngine`.

### 8. AI-solo harness

The runs in §2 are produced by `services/orchestrator/ai_solo.py`, triggered by the DAG `orchid_ai_solo_baseline` (one DAG run = one AI-solo run).

- **Same conditions as a candidate.** Each run gets:
  - a fresh sandbox container from the scenario image;
  - the same `README` brief;
  - the same chaos, injected by `ChaosEngine` inside the DAG task (Rule 3);
  - the same outcome checks, run after `SCENARIO_ENDED`.
- **The agent.** It uses the sub-agent model and temperature from the scenario config (`gpt-4o` at the scenario's `sub_agent_temperature`) through `LLMClient` (Rule 7).
  - It acts through a JSON protocol: `run` a shell command or `finish`.
  - Commands run as `timeout N bash -c "cd /home/coder/project && …"`.
  - Output is truncated in the middle before the model sees it.
  - The system prompt is versioned (`ai-solo-v1`, `data/scenarios/agents/baseline/ai_solo_system_v1.md`) and recorded on every run.
- **Telemetry is the candidate's.** The harness emits the same events a candidate session does, and `CODE_EXECUTED` carries the command and exit code only. The run is reduced with `run_from_events`, which is the same path used for candidates, so both sides are measured identically.
- **On-call check-in (fairness).** If the agent finishes before the fault lands, the harness waits for the fault plus a 60 s grace period, then sends one neutral check-in message ("you are still on call…").
  - The message never mentions chaos.
  - A candidate is still in the session when the fault lands. Without the check-in, the AI would be scored on a world it never saw.
- **Run outcomes.**
  - `finished`, `timeout`, `max_steps` and `protocol_failure` (3 unparseable replies) are recorded: they are genuine AI behaviour.
  - `llm_error` (the API failed) is **not** recorded, because it measures the provider, not the agent.
- **Storage.**
  - The full event log goes to `baselines/runs/<scenario_id>/<run_id>.json`, for audit.
  - The *(checks passed, duration)* summary is appended to the distribution with model, prompt version, end reason, steps, LLM calls and tokens.
  - Concurrent DAG runs (max 4) serialise the read-modify-write with a lock file and an atomic replace.
- **Action rules `-2`.** Recording a run exposed a misclassification. `nohup python3 pipeline.py > pipeline.log 2>&1 &` was classified as `mutate` because of the redirect.
  - A redirect now makes a command a change only when the command itself only reads or does nothing (`cat a > b`, `echo x > f`, `… | tee f`).
  - A run or test that writes its own log stays a run or test.
  - This changes Chaos Resilience and Verification for any session containing such commands, which is why the rule-table version changed.
- **Background traffic.** In a candidate session, the sandbox pipeline consumes the candidate's own prompts from Kafka. An AI-solo run has no candidate prompts, so without traffic `events_persisted` fails whatever the AI does.
  - `TrafficFeeder` emits one synthetic `PROMPT_SENT` every `traffic_interval_sec` (default 10 s) for the whole run.
  - It uses session ids `traffic-<hex>`, so the events never mix with a scored session.
  - `traffic_interval_sec` and `traffic_events` are recorded with each run. Runs recorded before the feeder have `None` for both.

### Versioning

`SCORING_VERSION` = **3.0.0**. Major, because:

- a dimension was added;
- `efficiency_ratio` changed meaning on v2 scenarios; and
- `chaos_resilience` changed method.

Fingerprints scored under 2.x must not be compared with 3.x on these dimensions.

## Consequences

**Enables**

- **Complementarity.** Efficiency can answer the buyer's real question: does this person make the AI better than it is alone?
- **Chaos Resilience is no longer gameable by volume**, and it explains itself: "diagnosed in 1 min, repaired, never verified".
- **Diligence is measured.** That completes the 4D mapping (Delegation, Description, Discernment, Diligence).
- **The strategy map** gives hiring managers a concrete interview prompt ("you never verified after the restart — walk me through that").
- **Live sessions now produce** `CODE_EXECUTED` and `CHAOS_INJECTED` events.

**Forecloses / costs**

- **Efficiency is `null` on every v2 scenario** until ≥ 20 real AI-solo runs are recorded per scenario. No baseline is fabricated; a test guards against shipping one with fewer runs. The harness (§8) exists, but the runs cost API money and need the sandbox image, Kafka and Airflow with the Docker socket. They have not been executed yet.
- **The action rules and HMM parameters are judgment calls.** Their behaviour is pinned by tests:
  - brute-force agreement of Viterbi and the forward algorithm;
  - Baum–Welch monotonicity;
  - metamorphic properties.
  
  Their *validity* is not established until beta data exists. Until then, read Chaos Resilience and Verification as exploratory.
- **Verification and the HMM see only what is recorded.** Editor edits in code-server are not commands, so a change made in the editor is not an `own_change` checkpoint. Candidates who work mostly in the editor have fewer checkpoints.
- **Recording command lines** is new personal data. The candidate notice must say so. Commands could contain secrets a candidate types; they are truncated, never include output, and are deleted with the candidate.
- **The outcome check commands are untested against a running sandbox.** Notably, `dag_loads` needs Airflow in the image, and the image currently installs only `workspace/requirements.txt`. Run both v2 scenarios end to end before the first beta session.
- **CLAUDE.md §10** gains a clarification: outcome checks observe incident resolution, never code correctness, and are always combined with process.

## Amendment: pre-merge code review (Sprint 18)

The review of PR #1 found three defects in this ADR's design. All three are fixed and tested.

- **Commands were never attributed to a session.** The sandbox is provisioned before a session exists, so `ORCHID_SESSION_ID` was never set inside it, and every command was dropped.
  - Now the provision DAG accepts an optional `container_id`. `services/orchestrator/sandbox_session.py` writes the session id to `/run/orchid/session_id` inside the container (`docker exec -u root`, id validated against `^[A-Za-z0-9_-]{1,128}$`).
  - The hook re-reads the binding at every prompt, so shells opened before binding start emitting once bound.
  - Teardown removes the file before ending the session.
- **Repeated and space-prefixed commands were invisible.** Debian's `~/.bashrc` sets `HISTCONTROL=ignoreboth` after `/etc/bash.bashrc`, so the history-number hook skipped them.
  - The hook now clears `HISTCONTROL` and `HISTIGNORE` at every prompt.
  - It records the history number on the first prompt without emitting, so a previous shell's last command is never sent.
  - This was verified in the `orchid-sandbox` image.
- **Outcome checks ran before `SCENARIO_ENDED`.** The session end time (`scoring._session_time_bounds`) is taken from `SCENARIO_ENDED`, so checks that ran first inflated it, and candidate sessions were ordered differently from AI-solo runs.
  - The teardown DAG now ends the session first and runs the checks after it, with `all_done`, so the checks still run if teardown failed.
  - `extract_outcome` does not depend on event order.
