# ADR-011: Airflow Runtime Isolation and Restricted Docker Access

**Status**: Accepted
**Date**: 2026-12-17

## Context

Before this decision, none of orchid's DAGs could run in the docker-compose Airflow:

- **Dependency conflict.** Airflow 2.8 pins SQLAlchemy < 2.0. orchid's services need SQLAlchemy ≥ 2.0 (`async_sessionmaker`, asyncpg). Installing orchid's requirements into Airflow's interpreter breaks one side or the other.
- **Missing code.** The Airflow containers mounted only `infra/airflow/dags`. `services/` and `data/` (scenario configs, AI-solo distributions, cassettes) were not available.
- **No Docker access.** Three DAGs drive sandbox containers:
  - `orchid_chaos_inject` lands the fault with `docker exec` (Rule 3);
  - `orchid_scenario_teardown` runs the outcome checks with `docker exec`;
  - `orchid_ai_solo_baseline` creates and removes a sandbox per run.

  The Airflow image had no docker CLI and no route to a daemon.

A related gap was in the sandbox image. It installed only the v1 workspace requirements, so the Silent Pipeline scenario (v2) had no Airflow or `qdrant-client`. The candidate could not test the DAG they are asked to fix, and the `dag_loads` outcome check could never pass.

## Decision

### 1. orchid runs in its own interpreter

- **The image.** `infra/airflow/Dockerfile` extends `apache/airflow:2.8.0-python3.11` with a virtualenv at `/opt/orchid-venv` holding the service requirements, plus `qdrant-client` and `neo4j`.
- **The task bodies.** They live in `services/airflow_tasks.py` as plain functions (`params: dict → dict`).
- **How a task runs.** Each DAG task calls `run_orchid("<task>", params)` (`infra/airflow/dags/_orchid.py`). It spawns `$ORCHID_PYTHON -m services.airflow_runner <task>`:
  - params go in on stdin as JSON;
  - the result comes back on the last stdout line, prefixed with `ORCHID_RESULT`;
  - the rest of the output streams into the Airflow task log;
  - a non-zero exit fails the task.
- **What a DAG file contains.** Only the DAG definition (CLAUDE.md §5.3). A unit test fails if a DAG file imports `services`, or names a task that does not exist.
- **Source is mounted, not baked.** `./services` is mounted read-only at `/opt/orchid/services` and `./data` at `/opt/orchid/data`, so code changes need no image rebuild.

We chose this over `@task.external_python` because that decorator pickles the function and its closure into the target interpreter. It needs Airflow's `dill`/`cloudpickle` in the orchid venv, and it is hard to unit-test. A subprocess with a JSON protocol has neither problem.

### 2. Docker only through a restricted proxy

- **Who touches the socket.** Only the `docker-proxy` service (`tecnativa/docker-socket-proxy`) mounts `/var/run/docker.sock`, read-only.
- **How Airflow reaches it.** Airflow has the docker CLI only, with `DOCKER_HOST=tcp://docker-proxy:2375`.
- **What is allowed.**
  - `CONTAINERS=1`, `EXEC=1` and `POST=1`: create, start, inspect, exec and remove containers.
  - Images, networks, volumes, system info, swarm, secrets and plugins are denied (HTTP 403).
- **The trade-off.** A compromised DAG task can still start a container from an image that is already present. It cannot pull images, read daemon info, or manage networks and volumes. Mounting the raw socket into Airflow would grant full root on the host.
- **Networking.** Sandbox containers started by the AI-solo DAG join `ORCHID_SANDBOX_NETWORK` (the compose default network) to reach Kafka.

### 3. Sandbox image: Silent Pipeline dependencies

- **Airflow.** The sandbox installs `apache-airflow==2.10.4` with the official constraints file for Python 3.11.
- **workspace_v2 requirements.** `qdrant-client` and `kafka-python` are installed on top.
- **Airflow configuration.** `AIRFLOW_HOME=/home/coder/.airflow` and `AIRFLOW__CORE__DAGS_FOLDER=/home/coder/project`, with examples off. There is no scheduler: the scenario only needs DAG parsing.
- **Verification.** `dag_loads` fails on the shipped DAG (`AirflowDagCycleException`) and passes once the cycle is removed.

## Consequences

- **The DAGs run in compose.** `docker compose build` builds `orchid-airflow:2.8.0`. In development the API runs on the host, so Airflow reaches it at `host.docker.internal:8000` (`ORCHID_API_BASE_URL`).
- **Database URL.** `.env`'s `TENANT_DB_URL` points at `localhost`, which is wrong inside a container. Compose overrides it for Airflow with `AIRFLOW_TENANT_DB_URL`, defaulting to `postgres:5432`.
- **Cost of the subprocess.** Each task pays a Python interpreter start-up (about 1 s). That is negligible next to the tasks themselves (minutes).
- **Image size.** The sandbox image grows by Airflow's footprint (about 400 MB).
- **Production.** These choices fit a single-host deployment. On Kubernetes, the proxy is replaced by `KubernetesPodOperator`, and orchid's image becomes the pod image.
