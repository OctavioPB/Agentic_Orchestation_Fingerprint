"""Process evidence from telemetry: actions, incident phases, verification units (Sprint 14).

Three layers, all pure and stdlib-only:

1. **Actions.** Every candidate move — a prompt, a correction, a terminal command — becomes
   one observation symbol. Terminal commands are classified by a transparent rule table
   (``classify_command``): inspect, test, run (ok / failed) or mutate. Commands that do
   neither (``cd``, ``clear``) are dropped.
2. **Incident HMM.** A four-state hidden Markov model (orient → diagnose → repair →
   verify) decodes the action sequence into phases with Viterbi (RESEARCH.md §4.4). Its
   parameters are expert-specified and versioned (``INCIDENT_HMM.version``) until beta
   data is large enough to fit them with ``baum_welch``. Changing them requires a version
   bump, like any scoring formula.
3. **Evidence extractors** for the scoring functions: post-chaos incident conformance
   (chaos_resilience) and verification units (verification, F1).

Nothing here reads code the candidate wrote; commands are classified by what they do to
the system, never by whether they are correct (CLAUDE.md §10).
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from services.evaluator.fingerprint import StrategyMap, StrategySegment

CommandKind = Literal["inspect", "test", "run", "mutate", "other"]

# ---------------------------------------------------------------------------
# 1. Command classification
# ---------------------------------------------------------------------------

# Version of the command and prompt rule tables below. Bump on any rule change.
COMMAND_CLASSIFIER_VERSION = "action-rules-2"

_SQL_WRITE_RE = re.compile(
    r"\b(update\s+\w+\s+set|delete\s+from|insert\s+(or\s+\w+\s+)?into|alter\s+table|"
    r"drop\s+(table|index|view)|create\s+(table|index|view|unique)|replace\s+into|vacuum)\b",
    re.IGNORECASE,
)
_SQL_READ_RE = re.compile(r"\b(select\b|pragma\b|explain\b)|\.schema\b|\.tables\b", re.IGNORECASE)
_QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
_HARMLESS_REDIRECT_RE = re.compile(r"\d*>>?\s*/dev/null|\d*>&\d+")

_MUTATE_HEADS = frozenset(
    {
        "rm",
        "mv",
        "cp",
        "touch",
        "mkdir",
        "rmdir",
        "chmod",
        "chown",
        "ln",
        "kill",
        "pkill",
        "killall",
        "truncate",
        "patch",
        "apt",
        "apt-get",
        "npm",
        "yarn",
    }
)
_MUTATE_SUBCOMMANDS = {
    "pip": {"install", "uninstall"},
    "pip3": {"install", "uninstall"},
    "git": {"commit", "checkout", "reset", "apply", "stash", "merge", "rebase", "restore"},
    "docker": {"restart", "stop", "rm", "kill"},
    "airflow": {"db", "connections", "variables"},
}
_TEST_RE = re.compile(
    r"\b(pytest|unittest|py_compile|ruff|mypy|flake8|pyflakes|--dry-run|"
    r"airflow\s+dags\s+(test|list-import-errors|list)|airflow\s+tasks\s+test)\b"
)
_INSPECT_HEADS = frozenset(
    {
        "cat",
        "head",
        "tail",
        "less",
        "more",
        "grep",
        "egrep",
        "rg",
        "ls",
        "find",
        "wc",
        "diff",
        "ps",
        "pgrep",
        "jq",
        "env",
        "printenv",
        "which",
        "stat",
        "file",
        "du",
        "df",
        "netstat",
        "ss",
        "nc",
        "ping",
        "dig",
        "nslookup",
        "top",
        "free",
        "journalctl",
        "kafka-topics",
        "kafka-topics.sh",
        "kafka-console-consumer",
        "kafka-console-consumer.sh",
        "kafka-consumer-groups",
        "kafka-consumer-groups.sh",
        "sqlite3",
        "tree",
        "awk",
        "sort",
        "uniq",
    }
)
_INSPECT_SUBCOMMANDS = {
    "git": {"diff", "status", "log", "show", "blame"},
    "docker": {"logs", "ps", "inspect"},
}
_RUN_HEADS = frozenset({"python", "python3", "bash", "sh", "node", "make", "uvicorn"})
_IGNORED_HEADS = frozenset({"cd", "clear", "export", "source", ".", "history", "exit", "pwd"})
_RANK: dict[CommandKind, int] = {"other": 0, "inspect": 1, "run": 2, "test": 3, "mutate": 4}


def classify_command(command: str) -> CommandKind:
    """What a terminal command does to the system. Compound commands take the strongest part.

    Precedence: mutate > test > run > inspect > other — ``pytest && git commit`` mutates.
    """
    text = command.strip()
    if not text:
        return "other"
    if _SQL_WRITE_RE.search(text):
        return "mutate"
    best: CommandKind = "other"
    # Split on shell operators outside quotes only (quoted SQL/regex may contain '|' or ';').
    for part in re.split(r"&&|\|\||;|\|", _QUOTED_RE.sub("''", text)):
        kind = _classify_simple(part.strip())
        if _RANK[kind] > _RANK[best]:
            best = kind
    if best in ("other", "run") and _SQL_READ_RE.search(text):
        # e.g. python3 -c "...execute('SELECT ...')": an inspection, not a pipeline run.
        best = "inspect"
    return best


def _classify_simple(part: str) -> CommandKind:
    if not part:
        return "other"
    if re.search(r"\bsed\s+(-\w*\s+)*-i", part):
        return "mutate"
    unquoted = _HARMLESS_REDIRECT_RE.sub("", _QUOTED_RE.sub("''", part))
    base = _classify_head(part)
    # Writing a file through a redirect or tee is a change — unless the command itself runs
    # or tests something and the redirect only captures its log (`nohup python3 x.py > x.log &`).
    if base in ("inspect", "other") and (">" in unquoted or re.search(r"\btee\b", unquoted)):
        return "mutate"
    return base


def _classify_head(part: str) -> CommandKind:
    if _TEST_RE.search(part):
        return "test"
    tokens = part.split()
    head = tokens[0].rsplit("/", 1)[-1]
    sub = tokens[1] if len(tokens) > 1 else ""
    if head in ("sudo", "nohup", "time") and len(tokens) > 1:
        return _classify_head(" ".join(tokens[1:]))
    if head in _IGNORED_HEADS:
        return "other"
    if head in _MUTATE_HEADS or sub in _MUTATE_SUBCOMMANDS.get(head, set()):
        return "mutate"
    if head in ("curl", "wget"):
        if re.search(r"(-X\s*(POST|PUT|DELETE|PATCH)|--data|\s-d\s|-O\b|-o\s)", part):
            return "mutate"
        return "inspect"
    if head in _INSPECT_HEADS or sub in _INSPECT_SUBCOMMANDS.get(head, set()):
        return "inspect"
    if head in ("echo", "printf"):
        return "inspect"
    if head in _RUN_HEADS or head.startswith("./") or head.endswith((".py", ".sh")):
        if re.search(r"\bseed\w*\.py\b", part):
            return "mutate"  # re-seeding resets the database
        return "run"
    if head == "airflow" and sub == "dags":
        return "run"
    return "other"


# ---------------------------------------------------------------------------
# Prompt intent
# ---------------------------------------------------------------------------

PromptKind = Literal["ask", "instruct"]

_INSTRUCT_VERBS = frozenset(
    {
        "apply",
        "fix",
        "change",
        "update",
        "replace",
        "add",
        "remove",
        "delete",
        "rename",
        "restart",
        "rewrite",
        "implement",
        "set",
        "patch",
        "modify",
        "refactor",
        "create",
        "drop",
        "migrate",
        "revert",
        "deploy",
        "write",
        "insert",
        "edit",
        "make",
        "move",
        "correct",
        "repair",
        "restore",
        "recreate",
        "reset",
        "kill",
        "commit",
        "install",
    }
)
_ASK_LEADS = frozenset(
    {
        "what",
        "why",
        "how",
        "which",
        "where",
        "when",
        "who",
        "is",
        "are",
        "does",
        "do",
        "can",
        "could",
        "should",
        "read",
        "list",
        "explain",
        "check",
        "inspect",
        "find",
        "show",
        "investigate",
        "diagnose",
        "verify",
        "confirm",
        "compare",
        "review",
        "look",
        "analyze",
        "analyse",
        "query",
        "trace",
        "identify",
        "tell",
        "describe",
        "summarize",
    }
)
_FILLER_WORDS = frozenset({"now", "please", "ok", "okay", "then", "next", "so", "alright", "go"})
_WORD_RE = re.compile(r"[a-z']+")


def classify_prompt(text: str) -> PromptKind:
    """Does the prompt ask the agent for information or instruct it to change something?

    Rule table (versioned with the command rules): an imperative change verb opening the
    prompt (after fillers like "now", "please") → instruct; an inquiry verb or question word
    opening it → ask; otherwise a question mark → ask; otherwise any change verb →
    instruct; default ask.
    """
    words = _WORD_RE.findall(text.lower())
    lead = next((w for w in words if w not in _FILLER_WORDS), "")
    if lead in _INSTRUCT_VERBS:
        return "instruct"
    if lead in _ASK_LEADS:
        return "ask"
    if "?" in text:
        return "ask"
    return "instruct" if any(w in _INSTRUCT_VERBS for w in words) else "ask"


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

Symbol = Literal["ask", "instruct", "correct", "inspect", "test", "run_ok", "run_fail", "mutate"]
SYMBOLS: tuple[Symbol, ...] = (
    "ask",
    "instruct",
    "correct",
    "inspect",
    "test",
    "run_ok",
    "run_fail",
    "mutate",
)
# Actions that observe the system rather than change it.
OBSERVING_SYMBOLS = frozenset({"inspect", "test", "run_ok", "run_fail"})
# Actions that engage with evidence: observing the system or challenging an agent's output.
# Asking an agent is part of diagnosing, but on its own never establishes a diagnosis —
# otherwise a stream of "what happened?!" prompts would earn credit (RESEARCH.md B6).
EVIDENCE_SYMBOLS = OBSERVING_SYMBOLS | {"correct"}


@dataclass(frozen=True)
class Action:
    event_id: str
    at: datetime
    symbol: Symbol
    agent: str | None = None
    target_event_id: str | None = None  # corrections: the response being corrected


def action_sequence(events: list[dict]) -> list[Action]:
    """Candidate actions in time order. Agent responses and system events are not actions."""
    actions: list[Action] = []
    for e in events:
        etype = e.get("event_type")
        ts = _parse_ts(e.get("timestamp", ""))
        if ts is None:
            continue
        payload = e.get("payload", {}) or {}
        eid = e.get("event_id", "")
        if etype == "PROMPT_SENT":
            kind = classify_prompt(str(payload.get("text", "")))
            actions.append(Action(eid, ts, kind, agent=payload.get("agent")))
        elif etype == "CORRECTION_ISSUED":
            actions.append(
                Action(
                    eid,
                    ts,
                    "correct",
                    agent=payload.get("agent"),
                    target_event_id=payload.get("original_event_id"),
                )
            )
        elif etype == "CODE_EXECUTED":
            ckind = classify_command(str(payload.get("command", "")))
            if ckind == "other":
                continue
            if ckind == "run":
                symbol: Symbol = "run_ok" if payload.get("exit_code", 0) == 0 else "run_fail"
            else:
                symbol = ckind
            actions.append(Action(eid, ts, symbol))
    actions.sort(key=lambda a: a.at)
    return actions


# ---------------------------------------------------------------------------
# 2. Hidden Markov model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HMM:
    version: str
    states: tuple[str, ...]
    symbols: tuple[str, ...]
    start: tuple[float, ...]
    trans: tuple[tuple[float, ...], ...]
    emit: tuple[tuple[float, ...], ...]

    def __post_init__(self) -> None:
        n, m = len(self.states), len(self.symbols)
        rows = [self.start, *self.trans, *self.emit]
        if len(self.trans) != n or len(self.emit) != n or len(self.start) != n:
            raise ValueError("HMM matrix shapes do not match the state count")
        if any(len(r) != n for r in self.trans) or any(len(r) != m for r in self.emit):
            raise ValueError("HMM matrix shapes do not match states/symbols")
        for row in rows:
            if any(p < 0 for p in row) or not math.isclose(sum(row), 1.0, abs_tol=1e-6):
                raise ValueError("every HMM probability row must be non-negative and sum to 1")

    def _obs_index(self, obs: Sequence[str]) -> list[int]:
        index = {s: i for i, s in enumerate(self.symbols)}
        try:
            return [index[o] for o in obs]
        except KeyError as exc:
            raise ValueError(f"unknown observation symbol {exc}") from None

    def viterbi(self, obs: Sequence[str]) -> list[str]:
        """Most likely state path (log-space)."""
        if not obs:
            return []
        o = self._obs_index(obs)
        n = len(self.states)
        lg = _safe_log
        delta = [lg(self.start[i]) + lg(self.emit[i][o[0]]) for i in range(n)]
        back: list[list[int]] = []
        for t in range(1, len(o)):
            step: list[int] = []
            nxt: list[float] = []
            for j in range(n):
                best_i = max(range(n), key=lambda i, j=j: delta[i] + lg(self.trans[i][j]))
                step.append(best_i)
                nxt.append(delta[best_i] + lg(self.trans[best_i][j]) + lg(self.emit[j][o[t]]))
            back.append(step)
            delta = nxt
        state = max(range(n), key=lambda i: delta[i])
        path = [state]
        for step in reversed(back):
            state = step[state]
            path.append(state)
        return [self.states[i] for i in reversed(path)]

    def log_likelihood(self, obs: Sequence[str]) -> float:
        """log P(obs | model) via the scaled forward algorithm."""
        _, scales = self._forward(self._obs_index(obs))
        return sum(math.log(c) for c in scales)

    def _forward(self, o: list[int]) -> tuple[list[list[float]], list[float]]:
        n = len(self.states)
        alphas: list[list[float]] = []
        scales: list[float] = []
        prev: list[float] | None = None
        for t, sym in enumerate(o):
            if t == 0:
                a = [self.start[i] * self.emit[i][sym] for i in range(n)]
            else:
                assert prev is not None
                a = [
                    sum(prev[i] * self.trans[i][j] for i in range(n)) * self.emit[j][sym]
                    for j in range(n)
                ]
            c = sum(a) or 1e-300
            a = [x / c for x in a]
            alphas.append(a)
            scales.append(c)
            prev = a
        return alphas, scales

    def _backward(self, o: list[int], scales: list[float]) -> list[list[float]]:
        n = len(self.states)
        betas = [[1.0] * n for _ in o]
        for t in range(len(o) - 2, -1, -1):
            for i in range(n):
                betas[t][i] = (
                    sum(
                        self.trans[i][j] * self.emit[j][o[t + 1]] * betas[t + 1][j]
                        for j in range(n)
                    )
                    / scales[t + 1]
                )
        return betas


def baum_welch(
    model: HMM,
    sequences: Sequence[Sequence[str]],
    *,
    iterations: int = 20,
    pseudocount: float = 0.01,
    version: str | None = None,
) -> tuple[HMM, list[float]]:
    """Re-estimate *model* on observation *sequences* (EM). Returns the model and the
    total log-likelihood before each iteration (non-decreasing up to the pseudocount).

    Meant for refitting the incident HMM on beta data; until then the expert-specified
    parameters are used. ``pseudocount`` keeps every probability strictly positive.
    """
    seqs = [model._obs_index(s) for s in sequences if s]  # noqa: SLF001
    if not seqs:
        raise ValueError("baum_welch needs at least one non-empty sequence")
    n, m = len(model.states), len(model.symbols)
    history: list[float] = []
    current = model
    for _ in range(iterations):
        start_acc = [pseudocount] * n
        trans_acc = [[pseudocount] * n for _ in range(n)]
        emit_acc = [[pseudocount] * m for _ in range(n)]
        total_ll = 0.0
        for o in seqs:
            alphas, scales = current._forward(o)  # noqa: SLF001
            betas = current._backward(o, scales)  # noqa: SLF001
            total_ll += sum(math.log(c) for c in scales)
            gammas = []
            for t in range(len(o)):
                g = [alphas[t][i] * betas[t][i] for i in range(n)]
                z = sum(g) or 1e-300
                gammas.append([x / z for x in g])
            for i in range(n):
                start_acc[i] += gammas[0][i]
                for t in range(len(o)):
                    emit_acc[i][o[t]] += gammas[t][i]
            for t in range(len(o) - 1):
                xi = [
                    [
                        alphas[t][i]
                        * current.trans[i][j]
                        * current.emit[j][o[t + 1]]
                        * betas[t + 1][j]
                        / scales[t + 1]
                        for j in range(n)
                    ]
                    for i in range(n)
                ]
                z = sum(map(sum, xi)) or 1e-300
                for i in range(n):
                    for j in range(n):
                        trans_acc[i][j] += xi[i][j] / z
        history.append(total_ll)
        current = HMM(
            version=version or f"{model.version}+bw",
            states=model.states,
            symbols=model.symbols,
            start=_normalise(start_acc),
            trans=tuple(_normalise(r) for r in trans_acc),
            emit=tuple(_normalise(r) for r in emit_acc),
        )
    return current, history


# Expert-specified incident model. Columns of ``emit`` follow SYMBOLS:
#    ask  instruct correct inspect test run_ok run_fail mutate
INCIDENT_HMM = HMM(
    version="incident-hmm-1",
    states=("orient", "diagnose", "repair", "verify"),
    symbols=SYMBOLS,
    start=(0.45, 0.35, 0.15, 0.05),
    trans=(
        (0.35, 0.45, 0.15, 0.05),  # orient: broad triage, mostly by asking agents
        (0.06, 0.54, 0.30, 0.10),  # diagnose: inspect state, reproduce, challenge agents
        (0.04, 0.16, 0.45, 0.35),  # repair: change the system, directly or via agents
        (0.08, 0.20, 0.17, 0.55),  # verify: test, re-run or inspect the result
    ),
    emit=(
        (0.37, 0.08, 0.04, 0.25, 0.02, 0.06, 0.14, 0.04),
        (0.25, 0.03, 0.12, 0.35, 0.05, 0.03, 0.15, 0.02),
        (0.04, 0.38, 0.08, 0.04, 0.02, 0.18, 0.06, 0.20),
        (0.04, 0.02, 0.02, 0.25, 0.30, 0.28, 0.06, 0.03),
    ),
)
REFERENCE_PATH = ("diagnose", "repair", "verify")


# ---------------------------------------------------------------------------
# 3a. Strategy map (F8)
# ---------------------------------------------------------------------------


def strategy_map(events: list[dict], model: HMM = INCIDENT_HMM) -> StrategyMap | None:
    """Decode the whole session into incident phases. None when there are no actions."""
    actions = action_sequence(events)
    if not actions:
        return None
    phases = model.viterbi([a.symbol for a in actions])
    t0 = _session_start(events) or actions[0].at
    t_end = _session_end(events)

    def sec(t: datetime) -> float:
        return round(max(0.0, (t - t0).total_seconds()), 1)

    segments: list[StrategySegment] = []
    for action, phase in zip(actions, phases, strict=True):
        if segments and segments[-1].phase == phase:
            segments[-1].n_actions += 1
            continue
        if segments:
            segments[-1].end_sec = sec(action.at)
        segments.append(
            StrategySegment(
                phase=phase, start_sec=sec(action.at), end_sec=sec(action.at), n_actions=1
            )
        )
    last = actions[-1].at
    segments[-1].end_sec = sec(t_end) if t_end and t_end > last else sec(last)

    transitions: dict[str, dict[str, int]] = {}
    for a, b in zip(phases, phases[1:], strict=False):
        row = transitions.setdefault(a, {})
        row[b] = row.get(b, 0) + 1
    share = {p: round(phases.count(p) / len(phases), 4) for p in model.states}
    chaos = _chaos_ts(events)
    return StrategyMap(
        model_version=model.version,
        phases=list(model.states),
        reference_path=list(REFERENCE_PATH),
        segments=segments,
        transitions=transitions,
        phase_share=share,
        n_actions=len(actions),
        session_sec=sec(t_end) if t_end else None,
        chaos_at_sec=sec(chaos) if chaos else None,
    )


# ---------------------------------------------------------------------------
# 3b. Post-chaos incident conformance (chaos_resilience)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IncidentConformance:
    n_actions: int
    phases: list[str]
    diagnosed: bool
    diagnose_latency_sec: float | None
    # 1 after diagnosis; 0.5 without prior diagnosis but verified afterwards; else 0
    repair_credit: float
    verified: bool
    # A repair was observed, whatever its credit (an unchecked blind repair earns 0 but
    # still happened; reports must not say otherwise).
    repaired: bool = False


def incident_conformance(
    events: list[dict], chaos_at: datetime, model: HMM = INCIDENT_HMM
) -> IncidentConformance:
    """Decode the actions after the chaos fault on their own (the fault resets the incident)
    and match them against the reference path diagnose → repair → verify.

    The candidate has *diagnosed* at the first action decoded as ``diagnose`` that engages
    with evidence (``EVIDENCE_SYMBOLS``); questions to agents alone never count.
    """
    actions = [a for a in action_sequence(events) if a.at > chaos_at]
    phases = model.viterbi([a.symbol for a in actions])
    first_diag = next(
        (
            i
            for i, (p, a) in enumerate(zip(phases, actions, strict=True))
            if p == "diagnose" and a.symbol in EVIDENCE_SYMBOLS
        ),
        None,
    )
    repair_idx: int | None = None
    repair_credit = 0.0
    if first_diag is not None:
        repair_idx = next(
            (i for i in range(first_diag + 1, len(phases)) if phases[i] == "repair"), None
        )
        if repair_idx is not None:
            repair_credit = 1.0
    if repair_idx is None:
        repair_idx = next((i for i, p in enumerate(phases) if p == "repair"), None)
    verified = repair_idx is not None and any(p == "verify" for p in phases[repair_idx + 1 :])
    # A repair without a diagnosis earns half credit only once its effect is checked
    # (mitigate first, then look). Unchecked, it cannot be told apart from panic: "fix it!"
    # to every agent decodes as repair too (scoring 3.1.0, ADR-020). Delegated and direct
    # repairs are treated alike.
    if repair_idx is not None and repair_credit == 0.0 and verified:
        repair_credit = 0.5
    return IncidentConformance(
        n_actions=len(actions),
        phases=phases,
        diagnosed=first_diag is not None,
        diagnose_latency_sec=(
            round((actions[first_diag].at - chaos_at).total_seconds(), 1)
            if first_diag is not None
            else None
        ),
        repair_credit=repair_credit,
        verified=verified,
        repaired=repair_idx is not None,
    )


# ---------------------------------------------------------------------------
# 3c. Verification units (F1)
# ---------------------------------------------------------------------------

# A check later than this after the response/change no longer counts as checking *it*.
VERIFICATION_WINDOW_SEC = 600.0


@dataclass(frozen=True)
class VerificationUnit:
    kind: Literal["agent_output", "own_change"]
    event_id: str
    at: datetime
    verified: bool


def verification_units(events: list[dict]) -> list[VerificationUnit]:
    """Moments where a diligent orchestrator checks before moving on.

    * ``agent_output`` — every agent response except a pure clarifying question. Checked
      if, before the candidate prompts that agent again or changes the system (and within
      ``VERIFICATION_WINDOW_SEC``), they observed the system (inspect, test, run) or
      corrected that response.
    * ``own_change`` — every mutating terminal command. Checked if the candidate observed
      the system before their next change (within the window).
    """
    actions = action_sequence(events)
    end = _session_end(events)
    units: list[VerificationUnit] = []

    for e in events:
        if e.get("event_type") != "AGENT_RESPONSE":
            continue
        payload = e.get("payload", {}) or {}
        if _is_clarifying_question(str(payload.get("text", ""))):
            continue
        at = _parse_ts(e.get("timestamp", ""))
        if at is None:
            continue
        rid, agent = e.get("event_id", ""), payload.get("agent")
        deadline = _deadline(at, end)
        verified = False
        for a in actions:
            if a.at <= at:
                continue
            if a.at > deadline:
                break
            if a.symbol == "correct" and a.target_event_id == rid:
                verified = True
                break
            if a.symbol in OBSERVING_SYMBOLS:
                verified = True
                break
            if a.symbol == "mutate" or (a.symbol in ("ask", "instruct") and a.agent == agent):
                break
        units.append(VerificationUnit("agent_output", rid, at, verified))

    for i, a in enumerate(actions):
        if a.symbol != "mutate":
            continue
        deadline = _deadline(a.at, end)
        verified = False
        for b in actions[i + 1 :]:
            if b.at > deadline or b.symbol == "mutate":
                break
            if b.symbol in OBSERVING_SYMBOLS:
                verified = True
                break
        units.append(VerificationUnit("own_change", a.event_id, a.at, verified))

    units.sort(key=lambda u: u.at)
    return units


def _is_clarifying_question(text: str) -> bool:
    stripped = text.strip()
    return stripped.endswith("?") and "`" not in stripped


def _deadline(at: datetime, end: datetime | None) -> datetime:
    limit = at + timedelta(seconds=VERIFICATION_WINDOW_SEC)
    return min(limit, end) if end is not None and end > at else limit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _safe_log(p: float) -> float:
    return math.log(p) if p > 0 else -1e9


def _normalise(row: Sequence[float]) -> tuple[float, ...]:
    total = sum(row)
    return tuple(x / total for x in row)


def _parse_ts(ts: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _first_ts(events: list[dict], etype: str) -> datetime | None:
    for e in events:
        if e.get("event_type") == etype:
            return _parse_ts(e.get("timestamp", ""))
    return None


def _session_start(events: list[dict]) -> datetime | None:
    return _first_ts(events, "SCENARIO_STARTED")


def _session_end(events: list[dict]) -> datetime | None:
    return _first_ts(events, "SCENARIO_ENDED")


def _chaos_ts(events: list[dict]) -> datetime | None:
    for e in events:
        if e.get("event_type") == "CHAOS_INJECTED":
            payload = e.get("payload", {}) or {}
            return _parse_ts(payload.get("injected_at") or e.get("timestamp", ""))
    return None
