# orchid · Agentic Orchestration Fingerprint

> **See how a technical leader thinks alongside AI, not just what code they can write.**

[![CI](https://github.com/OctavioPB/Agentic_Orchestation_Fingerprint/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/OctavioPB/Agentic_Orchestation_Fingerprint/actions/workflows/ci.yml)
![Status: Working prototype](https://img.shields.io/badge/status-Working%20prototype-C8982A?style=flat-square)
![Python 3.11+](https://img.shields.io/badge/Python%203.11%2B-003366?style=flat-square)
![FastAPI](https://img.shields.io/badge/FastAPI-003366?style=flat-square)
![Next.js 14](https://img.shields.io/badge/Next.js%2014-003366?style=flat-square)
![Kafka](https://img.shields.io/badge/Kafka-003366?style=flat-square)
![Airflow](https://img.shields.io/badge/Airflow-003366?style=flat-square)
![Claude](https://img.shields.io/badge/Claude-003366?style=flat-square)
![License: Proprietary](https://img.shields.io/badge/license-Proprietary-555555?style=flat-square)

orchid is an assessment platform for engineering leadership roles. The candidate resolves a simulated live incident by directing three AI agents. The hiring team receives a structured profile of how they delegated, checked and corrected those agents, with evidence for every claim.

## The problem

Technical interviews measure individual coding in isolation. Engineering leaders increasingly work by directing AI agents, and that is a different skill: noticing when an agent is confidently wrong, giving it the right context, and staying methodical when a second thing breaks. A whiteboard exercise shows none of it.

## What it does

| Feature | What it gives you |
|---|---|
| **Live incident simulation** | 60 minutes in a real VS Code workspace with a broken data pipeline and three AI teammates, each with a deliberate weakness |
| **Chaos injection** | A second failure mid-session that shows how the candidate adapts |
| **Five-dimension profile** | Efficiency, trust calibration, correction speed, task breakdown and resilience, with confidence intervals |
| **Evidence-grounded report** | Each claim cites the session events behind it, and code checks those citations |
| **Interview guide** | The same core questions for everyone, plus follow-ups tied to moments in the session |
| **Candidate feedback** | A plain-language report with no scores and no hiring signal |
| **Compliance pack** | Bias-audit data and a scoring model card, exportable for counsel and auditors |

## See it in action

The data shown is a demo tenant with four synthetic candidates.

![Fingerprint overview](docs/screenshots/session-overview.png)

| | |
|---|---|
| ![Strategy over time](docs/screenshots/session-strategy.png)<br>**Strategy:** what the candidate did in each phase of the incident | ![Evidence-grounded report](docs/screenshots/session-report.png)<br>**Report:** every claim linked to its evidence |

The full [product tour](docs/PRODUCT_TOUR.md) covers every screen.

## How it works

```mermaid
flowchart LR
    A[Candidate works<br/>the incident] --> B[Three AI agents<br/>DELTA · NOVA · ECHO]
    A --> C[Session events<br/>recorded]
    B --> C
    C --> D[Shadow Agent observes<br/>and never intervenes]
    D --> E[Profile assembled<br/>with uncertainty]
    E --> F[Hiring team dashboard]
```

## Quick start

You need Docker, Python 3.11+, Node.js 20+, and Anthropic and OpenAI API keys.

```bash
git clone https://github.com/OctavioPB/Agentic_Orchestation_Fingerprint.git
cd Agentic_Orchestation_Fingerprint
cp .env.example .env          # add your API keys and secrets
docker build -t orchid-sandbox:latest services/sandbox
docker compose build && docker compose up -d
```

Then start the API and the dashboard as described in [Setup](docs/SETUP.md). **Demo Access** on the login page opens the synthetic candidates.

## Built with

Python · FastAPI · Next.js · Apache Kafka · Apache Airflow · PostgreSQL · Qdrant · Neo4j · Claude (observer) · GPT-4o (candidate-facing agents)

## Status and limits

- Working prototype, demonstrated on synthetic candidates. No real candidate data is included.
- The profile has not yet been shown to predict job performance. The [validity study design](docs/adr/ADR-013-criterion-validity-study.md) describes how that would be tested.
- orchid describes and compares; it does not make hire or no-hire decisions.

## Documentation

| Document | What you will find |
|---|---|
| [Product tour](docs/PRODUCT_TOUR.md) | The scenario, the five dimensions and every screen |
| [Setup](docs/SETUP.md) | Installation, configuration and demo data |
| [Architecture](docs/ARCHITECTURE.md) | Components, repository layout and the 23 decision records |
| [API](docs/API.md) | Endpoints, OpenAPI spec and Postman collection |
| [Client onboarding](docs/onboarding/README.md) | Integration guide for hiring platforms |
| [Development](docs/DEVELOPMENT.md) | Tests and scoring regression checks |

## License

Proprietary. All rights reserved by Octavio Pérez Bravo.

---

<div align="center">

**OPB** · *From Pipeline to Decision*

[Octavio Pérez Bravo](https://github.com/OctavioPB) · Data & AI Strategy Architect

</div>
