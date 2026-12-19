# Airflow image able to run orchid's DAGs (build context: the repository root).
#
#   * /opt/orchid-venv — orchid's own interpreter. Airflow 2.8 pins SQLAlchemy < 2.0 and
#     orchid needs 2.0, so DAG tasks run orchid code here (infra/airflow/dags/_orchid.py →
#     services/airflow_runner.py) and never inside Airflow's interpreter.
#   * docker CLI only — no daemon and no socket. docker-compose points DOCKER_HOST at the
#     docker-socket-proxy service, which allows container and exec calls only.
#   * The orchid source is bind-mounted at /opt/orchid (ORCHID_HOME), not baked in.
FROM docker:27.3.1-cli AS dockercli

FROM apache/airflow:2.8.0-python3.11

USER root
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker

COPY services/api/requirements.txt          /tmp/orchid-req/api.txt
COPY services/evaluator/requirements.txt    /tmp/orchid-req/evaluator.txt
COPY services/telemetry/requirements.txt    /tmp/orchid-req/telemetry.txt
COPY services/orchestrator/requirements.txt /tmp/orchid-req/orchestrator.txt
COPY infra/airflow/requirements-orchid.txt  /tmp/orchid-req/requirements.txt
# The base image sets PIP_USER=true for Airflow; the orchid venv must not inherit it.
RUN PIP_USER=false python -m venv /opt/orchid-venv \
    && PIP_USER=false /opt/orchid-venv/bin/pip install --no-cache-dir --upgrade pip \
    && PIP_USER=false /opt/orchid-venv/bin/pip install --no-cache-dir -r /tmp/orchid-req/requirements.txt \
    && rm -rf /tmp/orchid-req

ENV ORCHID_HOME=/opt/orchid \
    ORCHID_PYTHON=/opt/orchid-venv/bin/python

USER airflow
