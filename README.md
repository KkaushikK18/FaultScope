# FaultScope v0.1

**FaultScope** is an AI-powered incident detection and root cause analysis platform for distributed systems.

Version 0.1 focuses on:
- Telemetry collection and normalization
- ML-based anomaly detection using Isolation Forest
- Rule-based baseline anomaly detection
- Automatic incident creation and management
- RESTful API for monitoring and management

## Architecture

```
Telemetry Source
    ↓
POST /api/v1/telemetry
    ↓
Validation & Normalization
    ↓
PostgreSQL
    ↓
Feature Extraction
    ↓
Anomaly Detection (Rule-Based or Isolation Forest)
    ↓
Incident Management
    ↓
API Response
```

## Technology Stack

- **Backend**: Python 3.11+, FastAPI, Pydantic
- **Database**: PostgreSQL 16
- **ML**: scikit-learn, pandas, NumPy
- **Infrastructure**: Docker, Docker Compose
- **Testing**: pytest

## Prerequisites

- Docker and Docker Compose
- Python 3.11 (the version used by the Docker image and validated dependencies)
- Git

## Quick Start

### 1. Clone the repository

```bash
git clone <repository-url>
cd FaultScope
```

### 2. (Optional) Configure environment

Compose has local-development defaults, so an environment file is not required. To override them, create a `.env` file in the project root. For example:

```env
FAULTSCOPE_POSTGRES_PASSWORD=replace-with-a-local-password
DEBUG=false
CORS_ORIGINS=http://localhost:3000
CORS_ALLOW_CREDENTIALS=false
```

The fallback database password in Compose is for local development only. Use a unique password for your local database. Compose passes the password separately from the connection URL so reserved characters are handled safely. If the named PostgreSQL volume already exists, changing `FAULTSCOPE_POSTGRES_PASSWORD` does not change the password stored inside that database; update the PostgreSQL role password as well or keep the existing value.

### 3. Start the application with Docker Compose

```bash
docker compose up -d --build
```

This will start:
- PostgreSQL database on port 5432
- FaultScope API on port 8000

### 4. Verify the application is running

```bash
curl http://localhost:8000/health
```

Expected readiness response (includes a live PostgreSQL check):
```json
{"status": "ready", "database": "available"}
```

`GET /live` is a process liveness check and does not depend on the database.

### 5. Access the API documentation

Open your browser and navigate to:
- Swagger UI: http://localhost:8000/docs
- ReDoc: http://localhost:8000/redoc

## Local Development Setup

### 1. Create a virtual environment

```bash
python -m venv venv
```

### 2. Activate the virtual environment

**Windows (PowerShell):**
```powershell
.\venv\Scripts\Activate.ps1
```

**Linux/Mac:**
```bash
source venv/bin/activate
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Set up PostgreSQL

Ensure PostgreSQL is running (via Docker Compose or locally) and the DATABASE_URL in `.env` is correct.

### 5. Run the application

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

## Project Structure

```
FaultScope/
├── app/
│   ├── api/                  # API routes
│   │   └── routes/
│   ├── core/                 # Core configuration
│   │   ├── config.py         # Settings management
│   │   ├── logging.py        # Logging configuration
│   │   └── exceptions.py     # Custom exceptions
│   ├── database/             # Database layer
│   │   ├── connection.py     # DB connection
│   │   └── models/           # SQLAlchemy models
│   ├── schemas/              # Pydantic schemas
│   ├── services/             # Business logic
│   ├── ml/                   # ML modules
│   │   ├── features/         # Feature engineering
│   │   └── detectors/        # Anomaly detectors
│   └── main.py               # FastAPI application
├── scripts/                  # Utility scripts
├── tests/                    # Test suite
├── models/                   # Trained ML models
├── migrations/                 # Alembic schema migrations
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
├── README.md
└── problems.md                 # Audit findings and fix report
```

## Database Schema

### Services
Stores monitored application services.
- `id` (UUID): Unique identifier
- `service_name` (VARCHAR): Service name
- `environment` (VARCHAR): Deployment environment
- `status` (VARCHAR): Health status
- `metadata` (JSONB): Additional metadata
- `created_at` (TIMESTAMP): Registration time

### Telemetry Records
Stores normalized telemetry data.
- `id` (BIGSERIAL): Record identifier
- `service_id` (UUID): Foreign key to services
- `timestamp` (TIMESTAMP): Telemetry timestamp
- `cpu_usage_percent` (FLOAT): CPU usage [0-100]
- `memory_usage_percent` (FLOAT): Memory usage [0-100]
- `request_rate` (FLOAT): Requests per second
- `error_rate_percent` (FLOAT): Error rate [0-100]
- `p95_latency_ms` (FLOAT): P95 latency in milliseconds
- `source` (VARCHAR): Telemetry source
- `labels` (JSONB): Additional labels

### Anomaly Results
Stores anomaly detection results.
- `id` (BIGSERIAL): Result identifier
- `service_id` (UUID): Foreign key to services
- `timestamp` (TIMESTAMP): Detection timestamp
- `is_anomaly` (BOOLEAN): Anomaly flag
- `anomaly_score` (FLOAT): Score [0-1] or NULL
- `model_name` (VARCHAR): Detector name
- `detection_metadata` (JSONB): Additional context

### Incidents
Stores automatically created incidents.
- `id` (UUID): Unique identifier
- `service_id` (UUID): Foreign key to services
- `status` (VARCHAR): open, investigating, resolved
- `severity` (VARCHAR): low, medium, high, critical
- `anomaly_score` (FLOAT): Triggering score
- `detection_model` (VARCHAR): Detector name
- `metadata` (JSONB): Incident context
- `created_at` (TIMESTAMP): Creation time
- `updated_at` (TIMESTAMP): Last update time
- `resolved_at` (TIMESTAMP): Resolution time (nullable)

## Configuration

All configuration is managed through environment variables. See `.env.example` for available options.

Key settings:
- `DATABASE_URL`: PostgreSQL connection string (used for local application runs)
- `FAULTSCOPE_POSTGRES_PASSWORD`: local Compose database role password; Compose uses a local-only fallback
- `DEBUG`: enables debug behavior and SQL echo; defaults to `false`
- `CORS_ORIGINS`: comma-separated allowed browser origins; empty by default
- `CORS_ALLOW_CREDENTIALS`: defaults to `false`; wildcard origins are rejected when enabled
- `MIN_TRAINING_SAMPLES`: Minimum samples required for ML training
- `RULE_*_THRESHOLD`: Thresholds for rule-based detection
- `ISOLATION_FOREST_*`: Isolation Forest parameters
- `SEVERITY_*_SCORE`: Incident severity thresholds

Normalized `request_rate` and `p95_latency_ms` values are limited to `1e12`; this generous contract limit avoids extreme values overflowing ML inference.

## Docker Commands

### Start services
```bash
docker-compose up -d
```

### Stop services while keeping containers and data
```bash
docker compose stop
```

### Remove containers and networks but keep database data
```bash
docker compose down
```

### View logs
```bash
docker-compose logs -f api
```

### Reset database (permanently deletes the named database volume)
```bash
docker compose down -v
docker compose up -d
```
Use `down -v` only when you intentionally want to erase all PostgreSQL data.

### Rebuild containers
```bash
docker compose up -d --build
```

## Testing

Run the tests with pytest:

```bash
python -m pytest -q
```

The PostgreSQL-backed end-to-end tests require an isolated database; see [`PHASE_1.md`](PHASE_1.md) for the safe Docker test setup. Optional coverage reporting requires installing `pytest-cov` separately.

## API Endpoints

The current v0.1 API is available under `/api/v1`; trailing slashes are accepted on collection routes. The complete Phase 1 workflow, acceptance test, Prometheus adapter setup, and troubleshooting guide is in [`PHASE_1.md`](PHASE_1.md).

### Health
- `GET /health` - Readiness check; returns `503` if PostgreSQL is unavailable
- `GET /live` - Process liveness check

### Services
- `POST /api/v1/services/` - Register a service
- `GET /api/v1/services/` - List services
- `GET /api/v1/services/{service_id}` - Get service details
- `PATCH /api/v1/services/{service_id}` - Update a service
- `DELETE /api/v1/services/{service_id}` - Delete a service and its related data
- `GET /api/v1/services/{service_id}/stats` - Get service statistics

### Telemetry
- `POST /api/v1/telemetry/` - Ingest telemetry and run anomaly detection
- `GET /api/v1/telemetry/{service_id}` - Query telemetry
- `GET /api/v1/telemetry/{service_id}/latest` - Get latest telemetry
- `GET /api/v1/telemetry/{service_id}/count` - Count telemetry records

### Anomalies
- `GET /api/v1/anomalies/{service_id}` - Query anomaly results
- `GET /api/v1/anomalies/{service_id}/count` - Count anomaly results
- `GET /api/v1/anomalies/detectors/info` - Get detector status; optional `service_id` scopes status to one service
- `POST /api/v1/anomalies/detectors/reload` - Reload ML model artifacts; optional `service_id` reloads one service's model

### Incidents
- `GET /api/v1/incidents/` - List incidents with optional filters
- `GET /api/v1/incidents/{incident_id}` - Get incident details
- `PATCH /api/v1/incidents/{incident_id}` - Update incident status/severity/metadata

## Troubleshooting

### Database connection fails
- Ensure PostgreSQL container is running: `docker-compose ps`
- Check database credentials in `.env`
- Verify network connectivity: `docker-compose logs postgres`

### API not responding
- Check API logs: `docker-compose logs api`
- Verify port 8000 is not in use: `netstat -an | findstr 8000` (Windows)
- Restart containers: `docker-compose restart`

### Import errors
- Ensure virtual environment is activated
- Reinstall dependencies: `pip install -r requirements.txt`

## Current Status and Next Work

The v0.1 core includes service management, normalized telemetry ingestion and persistence, rule-based cold-start detection, per-service Isolation Forest training/inference, automatic incident creation/deduplication, incident lifecycle routes, and Alembic startup migrations. `scripts/run_phase1_demo.py` exercises the full simulated-telemetry acceptance flow, including model training, a controlled anomaly, incident retrieval, and deduplication. `scripts/prometheus_to_faultscope.py` can poll Prometheus and send normalized records, but its PromQL must be configured from the actual metric names, labels, units, and resource limits in the chosen OpenTelemetry Demo deployment; those source-specific queries are deliberately not guessed. See [`PHASE_1.md`](PHASE_1.md) for the tested flow and setup details. Later roadmap capabilities (logs/traces ingestion, root-cause analysis, investigation agents, RAG, and remediation) remain out of scope.

Training uses an earliest-80% / newest-20% temporal split. The held-out records are assumed to be normal because v0.1 has no ground-truth labels; generated stress probes are smoke checks, not benchmark metrics. The Compose configuration is intended for local development, not production deployment. Authentication/authorization, production secrets management, and deployment hardening remain outside v0.1.

## License

[Add your license here]

## Contributing

[Add contribution guidelines here]

## Support

[Add support contact information here]
