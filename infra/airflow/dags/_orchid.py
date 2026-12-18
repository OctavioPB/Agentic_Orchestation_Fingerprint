"""Run an orchid task in orchid's own virtualenv (services/airflow_tasks.py).

Airflow 2.x pins SQLAlchemy < 2.0; orchid needs 2.0, so orchid code never runs inside the
Airflow interpreter. Each task spawns ``$ORCHID_PYTHON -m services.airflow_runner <task>``,
streams its output into the Airflow task log and returns the JSON result.

Not a DAG file: listed in .airflowignore.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

RESULT_PREFIX = "ORCHID_RESULT "
ORCHID_HOME = os.environ.get("ORCHID_HOME", str(Path(__file__).resolve().parents[3]))
ORCHID_PYTHON = os.environ.get("ORCHID_PYTHON", sys.executable)


def run_orchid(task: str, params: Any = None) -> dict:
    """Run ``services.airflow_tasks.<task>(params)`` and return its result dict."""
    payload = json.dumps(dict(params or {}), default=str)
    env = {**os.environ, "PYTHONPATH": ORCHID_HOME, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(
        [ORCHID_PYTHON, "-m", "services.airflow_runner", task],
        cwd=ORCHID_HOME,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(payload)
    proc.stdin.close()
    result: dict | None = None
    for line in proc.stdout:
        if line.startswith(RESULT_PREFIX):
            result = json.loads(line[len(RESULT_PREFIX):])
        else:
            print(line, end="")  # goes to the Airflow task log
    code = proc.wait()
    if code != 0 or result is None:
        raise RuntimeError(f"orchid task {task!r} failed (exit {code})")
    return result
