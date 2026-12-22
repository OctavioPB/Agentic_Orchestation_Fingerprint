# Development and testing

> Technical reference for [orchid · Agentic Orchestration Fingerprint](../README.md).

## Running tests

```bash
# Full unit test suite (1184 tests, no infrastructure required)
python -m pytest tests/unit/ -q

# Golden-session scoring regression (also part of the unit suite). After a deliberate
# scoring change: bump the version, then `update` and paste the drift table in the PR
python -m services.evaluator.golden check

# With coverage report
python -m pytest tests/unit/ --cov=services --cov-report=term-missing

# Integration tests (requires Docker — Kafka + Qdrant via testcontainers)
python -m pytest tests/integration/ -v

# Idempotency SQL against PostgreSQL (skipped unless the URL is set; use a disposable DB)
ORCHID_TEST_PG_URL=postgresql+asyncpg://orchid:orchid@localhost:5432/orchid_test \
  python -m pytest tests/integration/test_idempotency_pg.py -q

# Lint (ruff)
python -m ruff check services/
```
