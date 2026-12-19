"""Run one ``services.airflow_tasks`` function: JSON params on stdin, JSON result on stdout.

    echo '{"session_id": "..."}' | python -m services.airflow_runner teardown_session

Protocol: logs may go to stdout or stderr; the result is the **last stdout line**, prefixed
with ``ORCHID_RESULT `` so it cannot be confused with a log line. Exit code 0 on success,
1 on a task error (traceback on stderr), 2 on bad usage.
"""

from __future__ import annotations

import json
import sys
import traceback

RESULT_PREFIX = "ORCHID_RESULT "


def main(argv: list[str] | None = None) -> int:
    from services.airflow_tasks import TASKS

    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in TASKS:
        print(f"usage: airflow_runner <{'|'.join(sorted(TASKS))}>", file=sys.stderr)
        return 2
    from services.evaluator.agents.genai_telemetry import configure_from_env

    configure_from_env(f"orchid-airflow-{args[0]}")
    raw = sys.stdin.read()
    try:
        params = json.loads(raw) if raw.strip() else {}
        result = TASKS[args[0]](params)
    except Exception:  # noqa: BLE001 — reported to Airflow through the exit code
        traceback.print_exc(file=sys.stderr)
        return 1
    sys.stdout.write("\n" + RESULT_PREFIX + json.dumps(result, default=str) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
