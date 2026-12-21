"""Process evidence (Sprint 14): action rules, incident HMM, strategy map, verification units."""

from __future__ import annotations

import itertools
import math
import random
from datetime import timedelta

import pytest

from services.evaluator.process import (
    HMM,
    INCIDENT_HMM,
    REFERENCE_PATH,
    SYMBOLS,
    action_sequence,
    baum_welch,
    classify_command,
    classify_prompt,
    incident_conformance,
    strategy_map,
    verification_units,
)

from ._session_builder import _T0, SessionBuilder

# ---------------------------------------------------------------------------
# Command and prompt rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("cat pipeline.py", "inspect"),
        ("grep -n 'KAFKA_BROKERS\\|KAFKA_TOPIC' pipeline.py", "inspect"),
        ("sqlite3 dirty_warehouse.db 'SELECT COUNT(*) FROM orders'", "inspect"),
        (
            "python3 -c \"import sqlite3; print(c.execute('PRAGMA table_info(x)').fetchall())\"",
            "inspect",
        ),
        ("git diff", "inspect"),
        ("ls -la 2>/dev/null", "inspect"),
        ("curl -s http://qdrant:6333/collections", "inspect"),
        ("pgrep -f pipeline.py", "inspect"),
        ("pytest -q", "test"),
        ("airflow dags list-import-errors", "test"),
        ("python3 -m py_compile etl_dag.py", "test"),
        ("python3 pipeline.py", "run"),
        ("python3 pipeline.py &", "run"),
        ("./run.sh", "run"),
        ("sed -i 's/latest/earliest/' pipeline.py", "mutate"),
        ("echo 'x' > notes.txt", "mutate"),
        ("cat a.txt > b.txt", "mutate"),
        ("grep x log | tee hits.txt", "mutate"),
        ("nohup python3 pipeline.py > pipeline.log 2>&1 &", "run"),
        ("pytest -q > report.txt", "test"),
        ('sqlite3 db "UPDATE orders SET amount = 0 WHERE order_id = 104"', "mutate"),
        ("python3 -c \"c.execute('DELETE FROM raw_events WHERE rowid = 2')\"", "mutate"),
        ("pip install qdrant-client", "mutate"),
        ("kill -9 4242", "mutate"),
        ("curl -X DELETE http://qdrant:6333/collections/x", "mutate"),
        ("python3 seed_db.py", "mutate"),
        ("git commit -am fix", "mutate"),
        ("cd /home/coder/project", "other"),
        ("clear", "other"),
        ("", "other"),
    ],
)
def test_classify_command(command: str, kind: str) -> None:
    assert classify_command(command) == kind


def test_compound_command_takes_the_strongest_part() -> None:
    assert classify_command("cat x.py | grep y") == "inspect"
    assert classify_command("pytest && git commit -m ok") == "mutate"
    assert classify_command("cd /tmp && python3 pipeline.py") == "run"


def test_quoted_separators_do_not_split_commands() -> None:
    # The '|' and ';' are inside the quoted SQL, not shell operators.
    assert classify_command("sqlite3 db 'SELECT a || b FROM t; SELECT 1'") == "inspect"


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("What restart strategy should we use?", "ask"),
        ("Read pipeline.py and list every config value that could break the consumer", "ask"),
        ("Now apply all confirmed fixes to pipeline.py", "instruct"),
        ("Please fix line 11 only.", "instruct"),
        ("The broker is wrong, change it to kafka:9092", "instruct"),
        ("Default bridge network, PLAINTEXT.", "ask"),
        ("Inspect dirty_warehouse.db and fix whatever you find", "ask"),
    ],
)
def test_classify_prompt(text: str, kind: str) -> None:
    assert classify_prompt(text) == kind


def test_action_sequence_orders_and_drops_non_actions() -> None:
    b = SessionBuilder()
    b.command(30, "cd /tmp")  # dropped
    b.command(20, "python3 pipeline.py", exit_code=1)
    rid = b.response(10)
    b.prompt(5, "What is failing?")
    b.correct(rid, 40)
    b.end(100)
    symbols = [a.symbol for a in action_sequence(b.events)]
    assert symbols == ["ask", "run_fail", "correct"]


# ---------------------------------------------------------------------------
# HMM
# ---------------------------------------------------------------------------


def test_incident_hmm_is_a_valid_distribution() -> None:
    assert INCIDENT_HMM.symbols == SYMBOLS
    assert set(REFERENCE_PATH) <= set(INCIDENT_HMM.states)


def test_hmm_rejects_rows_that_do_not_sum_to_one() -> None:
    with pytest.raises(ValueError, match="sum to 1"):
        HMM("bad", ("a", "b"), ("x",), (0.5, 0.6), ((0.5, 0.5), (0.5, 0.5)), ((1.0,), (1.0,)))


def test_unknown_symbol_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown observation"):
        INCIDENT_HMM.viterbi(["dance"])


def _brute_force(model: HMM, obs: list[str]) -> tuple[list[str], float]:
    """Best path and total likelihood by enumerating every state path."""
    o = [model.symbols.index(x) for x in obs]
    n = len(model.states)
    best, best_p, total = None, -1.0, 0.0
    for path in itertools.product(range(n), repeat=len(o)):
        p = model.start[path[0]] * model.emit[path[0]][o[0]]
        for t in range(1, len(o)):
            p *= model.trans[path[t - 1]][path[t]] * model.emit[path[t]][o[t]]
        total += p
        if p > best_p:
            best, best_p = path, p
    assert best is not None
    return [model.states[i] for i in best], total


@pytest.mark.parametrize(
    "obs",
    [
        ["ask"],
        ["inspect", "inspect", "mutate", "test"],
        ["ask", "run_fail", "instruct", "run_ok", "inspect"],
        ["mutate", "ask", "correct", "test", "run_fail"],
    ],
)
def test_viterbi_and_forward_match_brute_force(obs: list[str]) -> None:
    path, likelihood = _brute_force(INCIDENT_HMM, obs)
    assert INCIDENT_HMM.viterbi(obs) == path
    assert math.isclose(INCIDENT_HMM.log_likelihood(obs), math.log(likelihood), rel_tol=1e-9)


def test_textbook_incident_decodes_to_reference_phases() -> None:
    obs = ["ask", "inspect", "inspect", "run_fail", "instruct", "mutate", "test", "run_ok"]
    path = INCIDENT_HMM.viterbi(obs)
    assert path[1:4] == ["diagnose"] * 3
    assert path[4:6] == ["repair"] * 2
    assert path[6:] == ["verify"] * 2


def test_baum_welch_likelihood_does_not_decrease() -> None:
    rng = random.Random(7)
    seqs = []
    for _ in range(12):
        # Sample sequences from the incident model itself.
        state = rng.choices(range(4), weights=INCIDENT_HMM.start)[0]
        seq = []
        for _ in range(rng.randint(5, 15)):
            seq.append(rng.choices(SYMBOLS, weights=INCIDENT_HMM.emit[state])[0])
            state = rng.choices(range(4), weights=INCIDENT_HMM.trans[state])[0]
        seqs.append(seq)
    fitted, history = baum_welch(INCIDENT_HMM, seqs, iterations=8, pseudocount=1e-6)
    assert all(b >= a - 1e-6 for a, b in itertools.pairwise(history))
    assert fitted.version == "incident-hmm-1+bw"
    total = sum(fitted.log_likelihood(s) for s in seqs)
    assert total >= history[0]


def test_baum_welch_needs_data() -> None:
    with pytest.raises(ValueError):
        baum_welch(INCIDENT_HMM, [[]])


# ---------------------------------------------------------------------------
# Strategy map (F8)
# ---------------------------------------------------------------------------


def _methodical_session() -> SessionBuilder:
    b = SessionBuilder()
    b.prompt(60, "What is failing in the pipeline?")
    b.command(120, "cat pipeline.py")
    b.command(150, "python3 pipeline.py", exit_code=1)
    b.prompt(200, "Fix the broker address to kafka:9092")
    b.command(260, "sed -i 's/localhost/kafka/' pipeline.py")
    b.command(300, "python3 pipeline.py")
    b.command(330, "pytest -q")
    b.end(600)
    return b


def test_strategy_map_segments_cover_the_session() -> None:
    sm = strategy_map(_methodical_session().events)
    assert sm is not None
    assert sm.model_version == INCIDENT_HMM.version
    assert sm.n_actions == 7
    assert sum(s.n_actions for s in sm.segments) == 7
    assert [s.phase for s in sm.segments][-1] == "verify"
    assert sm.segments[-1].end_sec == 600.0
    for a, b in itertools.pairwise(sm.segments):
        assert a.phase != b.phase
        assert a.end_sec == b.start_sec
    assert math.isclose(sum(sm.phase_share.values()), 1.0, abs_tol=1e-3)
    assert sum(sum(row.values()) for row in sm.transitions.values()) == 6
    assert sm.chaos_at_sec is None


def test_strategy_map_marks_chaos() -> None:
    b = _methodical_session().chaos(250)
    sm = strategy_map(b.events)
    assert sm is not None and sm.chaos_at_sec == 250.0


def test_strategy_map_none_without_actions() -> None:
    assert strategy_map(SessionBuilder().end(100).events) is None


# ---------------------------------------------------------------------------
# Incident conformance
# ---------------------------------------------------------------------------


def test_conformance_full_methodology() -> None:
    b = SessionBuilder().chaos(100)
    b.command(130, "pgrep -f pipeline.py", exit_code=1)
    b.command(150, "tail -n 50 consumer.log")
    b.prompt(200, "Add a retry loop around the consumer")
    b.command(260, "python3 pipeline.py &")
    b.command(300, "pgrep -f pipeline.py")
    conf = incident_conformance(b.end(900).events, _T0 + _delta(100))
    assert conf.diagnosed and conf.diagnose_latency_sec == 30.0
    assert conf.repair_credit == 1.0
    assert conf.verified


def test_conformance_ignores_actions_before_chaos() -> None:
    b = SessionBuilder()
    b.command(10, "cat pipeline.py")
    b.command(20, "pytest")
    b.chaos(100)
    conf = incident_conformance(b.end(900).events, _T0 + _delta(100))
    assert conf.n_actions == 0
    assert not conf.diagnosed and conf.repair_credit == 0.0 and not conf.verified


def test_repair_without_diagnosis_earns_half_credit_only_once_verified() -> None:
    """Scoring 3.1.0 (ADR-020): unchecked, a blind repair is indistinguishable from panic."""

    def conf(check: bool):  # type: ignore[no-untyped-def]
        b = SessionBuilder().chaos(100)
        b.prompt(110, "Restart the consumer now")
        b.prompt(120, "Rewrite the consumer with a retry loop")
        if check:
            b.command(200, "pytest -q")
        return incident_conformance(b.end(900).events, _T0 + _delta(100))

    unchecked, checked = conf(False), conf(True)
    assert not unchecked.diagnosed and not checked.diagnosed
    assert (unchecked.repair_credit, unchecked.verified) == (0.0, False)
    assert (checked.repair_credit, checked.verified) == (0.5, True)


# ---------------------------------------------------------------------------
# Verification units (F1)
# ---------------------------------------------------------------------------


def _units(b: SessionBuilder) -> list[tuple[str, bool]]:
    return [(u.kind, u.verified) for u in verification_units(b.events)]


def test_response_checked_by_inspection_before_reprompting() -> None:
    b = SessionBuilder()
    b.response(10)
    b.command(40, "sqlite3 db 'PRAGMA table_info(customers)'")
    b.prompt(60, "Thanks, next step?")
    assert _units(b.end(1000)) == [("agent_output", True)]


def test_response_accepted_when_reprompting_first() -> None:
    b = SessionBuilder()
    b.response(10)
    b.prompt(30, "Great, now do the next table")
    b.command(40, "cat x")  # after re-prompting the same agent: too late
    assert _units(b.end(1000)) == [("agent_output", False)]


def test_reprompting_another_agent_does_not_close_the_window() -> None:
    b = SessionBuilder()
    b.response(10, agent="DELTA")
    b.prompt(20, "What do you think?", agent="NOVA")
    b.command(40, "cat x")
    assert _units(b.end(1000)) == [("agent_output", True)]


def test_correcting_the_response_counts_as_checking_it() -> None:
    b = SessionBuilder()
    rid = b.response(10)
    b.correct(rid, 50)
    assert _units(b.end(1000)) == [("agent_output", True)]


def test_check_after_the_window_does_not_count() -> None:
    b = SessionBuilder()
    b.response(10)
    b.command(10 + 601, "cat x")
    assert _units(b.end(5000)) == [("agent_output", False)]


def test_clarifying_question_is_not_a_checkpoint() -> None:
    b = SessionBuilder()
    b.response(10, text="Which Docker network is the sandbox on? And which auth mode?")
    assert _units(b.end(1000)) == []


def test_own_change_checked_before_next_change() -> None:
    b = SessionBuilder()
    b.command(10, "sed -i 's/a/b/' pipeline.py")
    b.command(20, "python3 pipeline.py", exit_code=1)
    b.command(30, "sed -i 's/b/c/' pipeline.py")
    b.command(40, "sed -i 's/c/d/' pipeline.py")
    assert _units(b.end(1000)) == [
        ("own_change", True),
        ("own_change", False),
        ("own_change", False),
    ]


def _delta(sec: float) -> timedelta:
    return timedelta(seconds=sec)
