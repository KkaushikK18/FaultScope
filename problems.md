# FaultScope Problems and Fix Report

**Review date:** 2026-12-07  
**Scope:** Project brief, Markdown guides and milestone summaries, application code, database models, API schemas/routes, ML code and model metadata, scripts, Docker configuration, and tests.

This report distinguishes the high-priority problems fixed in this change from findings that remain for a later pass. The project brief describes a larger future AIOps platform, but the immediate acceptance target is v0.1: normalized telemetry → persistence → anomaly detection → incident creation and retrieval.

## Executive summary

Two high-priority gaps prevented the v0.1 workflow from working correctly:

1. Anomaly results were stored, but incidents were never created or exposed through the API.
2. The database dependency caught exceptions thrown by route handlers and rewrote expected HTTP errors as database 503 responses. It also did not retain the database generator for the duration of the request.

Both are fixed. The telemetry, anomaly, and incident records now share a transaction, active incidents are deduplicated per service, and incident list/read/update routes are registered. Detection failures roll back the pending telemetry transaction and return an error rather than silently returning success.

The added Docker ignore file also prevents local environment files and the host virtual environment from entering the image build context. The report file itself is explicitly unignored in `.gitignore` so Git can track it.

## High-priority problems fixed

### 1. Anomalies did not become incidents

**Problem and cause**

`AnomalyService` previously persisted an `AnomalyResult` and returned it. There was no incident service, no call from anomaly detection to incident management, and no incident router registered in the FastAPI application. An incident database model and Pydantic schemas existed, but they were unused.

**Effect on the project**

The central v0.1 acceptance flow could not complete: detecting abnormal telemetry did not create an incident, and callers had no incident API to query. Incident status transitions, severity, and duplicate suppression were also absent.

**Fix**

- Added `app/services/incident_service.py` for incident creation, active-incident deduplication, querying, and lifecycle updates.
- Added `app/services/incident_severity.py` as a dedicated severity policy. ML scores use the configured severity thresholds; rule-based results, which have no score, use the number of triggered rules. This is a severity mapping, not a probability calibration.
- Connected `AnomalyService.detect_from_telemetry` to create or update an incident whenever a detector marks a record anomalous.
- Deduplicated on active statuses (`open` and `investigating`). The service row is locked while checking/creating an incident so concurrent anomaly requests for the same service are serialized on PostgreSQL.
- Repeated evidence updates `anomaly_count`, `last_seen_at`, the latest anomaly ID, and the latest detector metadata. Severity can escalate but does not decrease while the incident remains active.
- Added `GET /api/v1/incidents/` with service/status/severity filters and pagination, `GET /api/v1/incidents/{incident_id}`, and `PATCH /api/v1/incidents/{incident_id}`.
- Incident resolution records `resolved_at`; reopening an incident clears it.
- Registered the incident router in `app/main.py`.

**Validation**

The PostgreSQL-backed integration test posts anomalous telemetry through the telemetry route, verifies one incident is updated for repeated events, exercises list and patch endpoints, verifies resolution, and confirms a new incident is opened after the prior one is resolved.

### 2. Database dependency rewrote normal route errors

**Problem and cause**

`get_database_session` wrapped `yield` in `except Exception`. FastAPI passes endpoint exceptions through yielded dependencies during cleanup, so expected route errors such as 400, 404, and 409 could be caught and replaced with `503 Database service unavailable`. It also called `next(get_db())` on a temporary generator, which could close the session before the route finished using it. If acquisition failed before assigning `db`, the `finally` block could also reference an unbound variable.

**Effect on the project**

Clients could receive the wrong status and message for ordinary validation, missing-resource, and duplicate-resource cases. Session lifetime was not reliably scoped to the request.

**Fix**

`get_database_session` now retains the `get_db()` generator until request teardown and closes that generator in `finally`. Error translation is limited to session acquisition; exceptions raised by route handlers are not caught by the dependency and retain their intended status. A session-acquisition error still maps to 503, and the unbound-session cleanup path is removed.

**Validation**

Unit tests inject 400, 404, and 409 exceptions through the yielded dependency and assert each exception is propagated unchanged. A separate test verifies session-acquisition failure maps to 503 and the generator is closed.

### 3. Failure during anomaly processing could be reported as success or leave partial data

This was addressed as part of making incident creation reliable.

**Problem and cause**

Telemetry was committed before detection. Detection exceptions were logged and swallowed, so the API could return 201 even though no anomaly result or incident existed. Model initialization also occurred outside the inner detection handler.

**Effect on the project**

The caller could not tell that detection had failed; the database could contain telemetry without the anomaly/incident result required by the v0.1 pipeline.

**Fix**

- `TelemetryService.ingest_telemetry` supports a caller-owned transaction.
- The telemetry route flushes the telemetry row without committing it.
- Anomaly persistence and incident creation/update now flush into that same SQLAlchemy transaction; the anomaly service commits after all required work succeeds.
- The anomaly service is constructed inside the guarded processing block.
- On detection/incident failure, the route rolls back and returns 500 with an explicit message that telemetry was not stored.

**Validation**

An integration test forces detection to fail, verifies a 500 response, and confirms no telemetry record remains for that request.

### 4. Docker build context included local-only files

**Problem and cause**

The Dockerfile copied the entire build context, and no `.dockerignore` existed. `.gitignore` does not filter Docker build contexts. This could copy the local virtual environment and `.env` files into the image; the virtual environment also made builds unnecessarily large and slow.

**Fix**

Added `.dockerignore` rules for `.env` files, virtual environments, Git data, Python caches, and test/build artifacts. The trained model directory remains available to the image as needed. A clean Docker image build then completed successfully.

**Security note**

Private environment files were not opened or inspected. The risk was that Docker could include them, not a verified claim that a particular secret was present. The new ignore rules exclude them from future image builds.

## Other findings still open

These were not part of the high-priority fix requested in this pass. They remain relevant to project correctness or readiness.

### 1. The latest Isolation Forest is global, while training is per service

`scripts/train_anomaly_model.py` filters training data by one service ID and saves that ID in model metadata. `ModelLoader` publishes every run to one `isolation_forest_latest` alias, and inference does not compare that metadata with the incoming service ID. The checked-in model metadata is for one specific service.

**Effect:** multiple services may be scored against a model trained on another service's telemetry; retraining for one service replaces the shared model. A future change should either use per-service model selection or explicitly define and evaluate a shared model strategy.

### 2. Non-finite/extreme telemetry values are not fully rejected

`request_rate` and `p95_latency_ms` have nonnegative constraints but no finite-value check or practical upper bound. Feature extraction casts values to `float32`, where extreme finite values can overflow to infinity. This can make detection fail even though the telemetry row passed schema validation.

**Suggested follow-up:** reject NaN/infinity explicitly in the Pydantic contract and decide domain-appropriate maximums or use a safe numeric representation in feature extraction.

### 3. Latest/count queries do not validate service existence

`TelemetryService.get_latest_telemetry` and `count_telemetry`, plus `AnomalyService.count_anomalies`, query by UUID without first checking that the service exists. Unknown IDs can return an empty list/count instead of 404.

### 4. Model artifact handling needs hardening

- The API constructs `AnomalyService` and loads model artifacts from disk for each request that uses that service, adding repeated disk I/O and deserialization.
- Publishing the `latest` model deletes the old directory and copies the replacement in place. A concurrent load can observe a partial directory; publication should eventually be atomic.
- The model path is relative to the process working directory. Training and inference launched from different directories can use different model locations.
- Normalized Isolation Forest scores are clamped to the min/max observed during training. Scores beyond that range saturate at 0 or 1 and should not be treated as calibrated probabilities.

### 5. Existing-database schema evolution has no migration workflow

Application startup uses `Base.metadata.create_all()`. That creates missing tables, but it does not alter existing tables to match changed models. Alembic is listed as a dependency, but no migration configuration or migration directory was found.

### 6. Readiness and deployment configuration are development-oriented

- `/health` always reports healthy and does not check database connectivity; Compose has no API health check.
- CORS allows every origin while credentials are enabled. Configure explicit trusted origins before using credentialed browser requests.
- Compose uses a fixed database password, `DEBUG=true` (which enables SQL echo), and Uvicorn reload. Treat this Compose file as local development configuration, not production deployment configuration.

### 7. Service deletion can be expensive for high-volume services

The SQLAlchemy service relationships use ORM delete cascades. Deleting a service can load and delete related telemetry rows through the ORM rather than relying solely on database-side `ON DELETE CASCADE`. For large telemetry histories this can be slow and memory-intensive.

### 8. Documentation and test status are inconsistent

- `README.md` still says API routes are coming in a later milestone, although service, telemetry, and anomaly routes are present.
- The milestone summaries describe completion, but before this change the test directories had no pytest test cases; the PowerShell script is a smoke/integration script rather than a comprehensive automated suite.
- `test_milestone2.ps1` uses a fixed service name/environment, so rerunning it against the same database can hit the service uniqueness constraint.
- `.gitignore` ignores `*.md` and `*.ps1` broadly. `!problems.md` was added so this report can be tracked, but other future Markdown/PowerShell files may still be ignored.

### 9. Live telemetry collection is not implemented yet

The current application accepts normalized telemetry through its API. There is no Prometheus/OpenTelemetry collector integration in the reviewed code. The project brief explicitly sequences simulated/API telemetry first and live collection later, so this is a planned phase rather than a defect in the current API-first milestone. It remains necessary for the eventual live-product demonstration.

## Validation performed

- Built the API Docker image successfully after adding `.dockerignore`.
- Ran the unit and PostgreSQL-backed integration suite in Docker using the isolated `faultscope_test` database: **14 passed**.
- Imported `app.main` in the Docker image and verified the incident routes are registered under `/api/v1/incidents`.
- Pytest reports one pre-existing Pydantic warning: the field name `model_name` conflicts with a protected namespace. It did not fail the suite.
- The local Windows virtual environment does not have pytest installed; tests were run with the project’s Docker image and pinned dependencies instead.
- Private environment files and serialized model binaries were not inspected.
