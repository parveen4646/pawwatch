# 🐾 PawWatch — Smart Dog Health Collar Platform

> A full-stack, production-grade wearable system for dogs.  
> Think Apple Watch for dogs — biometrics, GPS, activity, sleep, bark analysis, AI health insights.

---

## Architecture Overview

```
┌─────────────────────────────────────────────────────┐
│  HARDWARE COLLAR  (ESP32-S3)                        │
│  IMU · HR · SpO2 · Temp · GPS · Microphone · Env   │
└──────────────────────┬──────────────────────────────┘
                       │ MQTT over LTE/BLE
┌──────────────────────▼──────────────────────────────┐
│  CLOUD PLATFORM                                     │
│  FastAPI ingest → Kafka → Flink → TimescaleDB       │
│  AI Agents: Health · Activity · Location · Nutrition│
│  Orchestrator Agent (PM / planner)                  │
└──────────────────────┬──────────────────────────────┘
                       │ REST + WebSocket
┌──────────────────────▼──────────────────────────────┐
│  CLIENT APPS                                        │
│  React Native (iOS/Android) · Next.js Dashboard    │
│  Vet Portal · AI Chat Interface                     │
└─────────────────────────────────────────────────────┘
```

## Repository Structure

```
pawwatch/
├── firmware/          # ESP32-S3 FreeRTOS firmware (C/C++)
├── backend/           # Python FastAPI + AI agents
│   ├── app/
│   │   ├── api/       # REST + WebSocket routes
│   │   ├── agents/    # Health, Activity, Location, Nutrition, Orchestrator
│   │   ├── core/      # Config, security, logging, events
│   │   ├── db/        # TimescaleDB + Redis connections
│   │   ├── models/    # SQLAlchemy + Pydantic schemas
│   │   ├── services/  # Business logic layer
│   │   └── utils/     # Helpers, signal processing
│   ├── tests/
│   └── migrations/    # Alembic migrations
├── frontend/          # React Native + Next.js
│   └── src/
│       ├── components/
│       ├── screens/
│       ├── hooks/
│       ├── services/
│       └── store/     # Zustand
├── infra/
│   ├── docker/        # Docker Compose (local dev)
│   ├── k8s/           # Kubernetes manifests (prod)
│   └── terraform/     # AWS infra as code
└── docs/              # ADRs, API spec, hardware BOM
```

## Quick Start (Local)

```bash
# 1. Prerequisites: Docker, Docker Compose, Node 20+, Python 3.12+
git clone https://github.com/yourorg/pawwatch

# 2. Start all services
cd infra/docker
docker compose up -d

# 3. Run migrations
cd ../../backend
pip install -r requirements.txt
alembic upgrade head

# 4. Start backend dev server
uvicorn app.main:app --reload --port 8000

# 5. Start frontend
cd ../frontend
npm install && npm run dev
```

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Firmware | ESP32-S3, FreeRTOS, MicroPython simulator |
| Ingest | FastAPI, MQTT (Mosquitto), WebSocket |
| Streaming | Apache Kafka, Apache Flink |
| Database | TimescaleDB (time-series), PostgreSQL, Redis |
| AI Agents | LangGraph + Claude claude-sonnet-4-20250514 |
| Mobile | React Native (Expo) |
| Web | Next.js 14, TailwindCSS |
| Infra | Docker Compose (local), Kubernetes + AWS ECS (prod) |
| Observability | Prometheus, Grafana, Sentry |
| CI/CD | GitHub Actions |

## Key Features

- **Real-time biometrics**: Heart rate, SpO2, body temperature every 5 seconds
- **Activity tracking**: Steps, distance, calories, sleep stages, rest quality
- **GPS tracking**: Live map, geo-fence alerts, location history
- **Bark analysis**: Frequency + intensity classification (stress, excitement, pain)
- **AI health reports**: Daily/weekly summaries with anomaly detection
- **Vet sharing**: One-click export of full health timeline
- **Multi-dog support**: Manage entire pack from one account
- **Offline-first collar**: 72h local buffer, sync on reconnect
