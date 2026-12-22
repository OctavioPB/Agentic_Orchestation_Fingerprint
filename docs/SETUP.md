# Setup and installation

> Technical reference for [orchid · Agentic Orchestration Fingerprint](../README.md).

## Prerequisites

- **Docker** 24+ and **Docker Compose** v2
- **Python** 3.11+
- **Node.js** 20+ and npm 10+
- **Make** (optional but recommended)
- API keys: `ANTHROPIC_API_KEY` (Shadow Agent) and `OPENAI_API_KEY` (sub-agents + embeddings)

## Setup and installation

### 1. Clone and configure environment

```bash
git clone https://github.com/OctavioPB/Agentic_Orchestation_Fingerprint.git
cd Agentic_Orchestation_Fingerprint
cp .env.example .env
```

Edit `.env` with your credentials:

```bash
# Required — LLM providers
ANTHROPIC_API_KEY=sk-ant-...
OPENAI_API_KEY=sk-...

# Required — JWT signing
API_SECRET_KEY=your-random-secret-min-32-chars

# Required — Admin console
ADMIN_SECRET_KEY=your-admin-secret

# Generated automatically on first run — you can leave these as-is for local dev
KAFKA_BOOTSTRAP_SERVERS=localhost:29092
QDRANT_HOST=localhost
NEO4J_URI=bolt://localhost:7687
NEO4J_USER=neo4j
NEO4J_PASSWORD=orchid-local
TENANT_DB_URL=postgresql+asyncpg://orchid:orchid@localhost:5432/orchid
```

### 2. Start infrastructure

```bash
# Build the sandbox and Airflow images (Airflow gets orchid's own venv, see ADR-011)
docker build -t orchid-sandbox:latest services/sandbox
docker compose build

# Start all services: Kafka, Qdrant, Neo4j, Postgres, Airflow, schema registry, and the
# docker-socket-proxy that gives Airflow container + exec access only
docker compose up -d

# Verify all services are healthy (allow ~60s on first run)
docker compose ps
```

### 3. Install Python dependencies

```bash
# Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate       # macOS/Linux
.venv\Scripts\activate          # Windows

# Install all service dependencies
pip install -r services/api/requirements.txt
pip install -r services/evaluator/requirements.txt
pip install -r services/telemetry/requirements.txt
pip install -r requirements-dev.txt
```

### 4. Install dashboard dependencies

```bash
cd services/dashboard
npm install
cd ../..
```

### 5. Initialize the database

```bash
# Schema is created automatically on API startup; or run manually:
python -c "
import asyncio
from services.api.database import init_db
asyncio.run(init_db())
"
```

## Quick start

### Start the API

```bash
uvicorn services.api.main:app --reload --port 8000
```

API available at `http://localhost:8000`. Interactive docs at `http://localhost:8000/docs`.

### Start the dashboard

```bash
cd services/dashboard
npm run dev
```

Dashboard available at `http://localhost:3000`.

### Seed synthetic beta data

```bash
# Generate 3 tenants × 2 sessions each as JSON fixtures
python data/synthetic/seed_generator.py

# Or POST directly to a running API
python data/synthetic/seed_generator.py --api http://localhost:8000

# Custom counts
python data/synthetic/seed_generator.py --tenants 5 --sessions 3
```

### Log in to the dashboard

1. Open `http://localhost:3000` — you are redirected to `/login`
2. Generate a JWT token for a test tenant:

```bash
python -c "
from services.api.auth import create_access_token
print(create_access_token('tenant-apex-capital-beta'))
"
```

3. Paste the token into the login page → you are redirected to the Sessions list

### Explore the demo data

On the login page, **Demo Access** signs you in to a demo tenant. On first use it seeds four synthetic sessions on the v2 scenarios, one for each working style.

These fingerprints are real assembler output, not hand-written JSON. Scripted v2 sessions run through `assemble_fingerprint`. A deterministic stand-in replaces the Shadow Agent and the report writer, so the build makes no API calls. The fixture is checked in at `data/synthetic/demo/demo_fingerprints.json`. To rebuild it after a scoring change:

```bash
python -m data.synthetic.demo.build_demo_fingerprints
```

The next Demo Access login re-seeds the demo tenant automatically.

### Use the Admin console

1. Navigate to `http://localhost:3000/admin`
2. Enter the `ADMIN_SECRET_KEY` value from your `.env`
3. Use **Generate beta fixtures** to populate the platform with synthetic tenants, candidates, sessions, and fingerprints
4. View all tenants in the registry; delete any with the **Delete** button
