"""Airflow ↔ orchid wiring: DAG files stay thin, tasks run in orchid's interpreter.

Airflow is not installed in the test environment; the DAG files are checked statically
and the runner is exercised through a real subprocess.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from services import airflow_runner
from services.airflow_tasks import TASKS

ROOT = Path(__file__).resolve().parents[2]
DAGS = ROOT / "infra" / "airflow" / "dags"
DAG_FILES = sorted(p for p in DAGS.glob("orchid_*.py"))


def _load_orchid_helper():  # noqa: ANN202
    spec = importlib.util.spec_from_file_location("_orchid", DAGS / "_orchid.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("path", DAG_FILES, ids=lambda p: p.stem)
def test_dag_files_never_import_orchid_services(path: Path) -> None:
    """Airflow pins SQLAlchemy < 2; orchid code must only run in the orchid venv."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("services"), path.name
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("services") for a in node.names), path.name


@pytest.mark.parametrize("path", DAG_FILES, ids=lambda p: p.stem)
def test_every_dag_task_names_a_real_orchid_task(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    called = [
        n.args[0].value
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and getattr(n.func, "id", "") == "run_orchid"
        and n.args
        and isinstance(n.args[0], ast.Constant)
    ]
    assert called, f"{path.name} runs no orchid task"
    assert set(called) <= set(TASKS), set(called) - set(TASKS)


def test_helper_is_airflow_ignored() -> None:
    assert "_orchid" in (DAGS / ".airflowignore").read_text(encoding="utf-8")


def test_runner_protocol_in_process(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO('{"a": 1}'))
    assert airflow_runner.main(["ping"]) == 0
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert last.startswith(airflow_runner.RESULT_PREFIX)
    assert json.loads(last[len(airflow_runner.RESULT_PREFIX) :]) == {"ok": True, "echo": {"a": 1}}


def test_runner_rejects_unknown_task() -> None:
    assert airflow_runner.main(["nope"]) == 2


def test_runner_reports_task_errors(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("{}"))
    assert airflow_runner.main(["provision_session"]) == 1  # missing scenario_id


def test_run_orchid_through_a_real_subprocess(monkeypatch) -> None:  # noqa: ANN001
    helper = _load_orchid_helper()
    monkeypatch.setattr(helper, "ORCHID_HOME", str(ROOT))
    monkeypatch.setattr(helper, "ORCHID_PYTHON", sys.executable)
    assert helper.run_orchid("ping", {"x": "y"}) == {"ok": True, "echo": {"x": "y"}}
    with pytest.raises(RuntimeError, match="provision_session"):
        helper.run_orchid("provision_session", {})


def test_runner_module_entrypoint() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "services.airflow_runner", "ping"],
        input="{}",
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().splitlines()[-1] == 'ORCHID_RESULT {"ok": true, "echo": {}}'
