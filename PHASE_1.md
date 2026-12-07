# FaultScope Phase 1 — v0.1 End-to-End Guide

This is the canonical guide for the first working FaultScope release. It describes what is implemented, how the data moves through the system, how to run the complete acceptance example, and how to test it without touching the persistent development database.

## Phase 1 goal

For a registered service, FaultScope accepts normalized telemetry, stores it in PostgreSQL, trains and loads a service-specific Isolation Forest, detects abnormal telemetry, persists the anomaly, creates an incident, and avoids opening duplicate active incidents for repeated anomalies. A rule-based detector handles cold start before a service model is available.

The primary v0.1 flow is:

```text
Simulated source or Prometheus adapter
                 ↓
       Normalized telemetry contract
                 ↓
        POST /api/v1/telemetry/
                 ↓
             PostgreSQL
                 ↓
      Five-feature extraction
                 ↓
 Per-service Isolation Forest, if loaded
       otherwise rule-based baseline
                 ↓
      Persist anomaly result
                 ↓
 Create/update one active service incident
                 ↓
     Query through the REST API
```

## What is included

- Service registration, lookup, update, listing, and deletion.
- Normalized telemetry validation and historical storage.
- Configurable rule thresholds for CPU, memory, error rate, and P95 latency.
- Per-service Isolation Forest training, immutable model artifacts, model reload/status, and inference.
- Transactional telemetry, anomaly, and incident writes: an unexpected detection/persistence failure does not return a successful ingest while leaving partial state.
- Anomaly query APIs and incident query/lifecycle APIs.
- Active incident deduplication: `open` and `investigating` incidents are reused; additional anomaly evidence increments `meta.anomaly_count` and updates the latest evidence.
- A deterministic end-to-end simulator: `scripts/run_phase1_demo.py`.
- A Prometheus polling adapter: `scripts/prometheus_to_faultscope.py`. It requires PromQL configured against observed source metrics; it does not guess metric names or units.
- Unit and PostgreSQL integration tests.

Not part of Phase 1: logs/traces ingestion, fault classification, RCA, AI agents, RAG, automated remediation, Kafka/Redis, a frontend, authentication/RBAC, or production/cloud deployment hardening.

## Telemetry contract and units

Every sample contains a UTC/timezone-aware timestamp, a registered FaultScope `service_id`, and all five metrics:

| Field | Contract |
|---|---|
| `cpu_usage_percent` | `0`–`100` percent |
| `memory_usage_percent` | `0`–`100` percent |
| `request_rate` | Requests per second, non-negative |
| `error_rate_percent` | `0`–`100` percent |
| `p95_latency_ms` | Non-negative milliseconds |

`source` and `labels` are optional metadata. The API rejects missing required metrics, timezone-naive timestamps, non-finite values, and out-of-range percentages before persistence or detection.

Example request:

```json
{
  "service_id": "00000000-0000-4000-8000-000000000001",
  "timestamp": "2026-12-07T12:00:00Z",
  "cpu_usage_percent": 45.0,
  "memory_usage_percent": 62.0,
  "request_rate": 100.0,
  "error_rate_percent": 1.5,
  "p95_latency_ms": 120.0,
  "source": "simulator",
  "labels": {"phase": "normal"}
}
```

Use the ID returned by `POST /api/v1/services/`; the ID above is only illustrative.

## Detection and model behavior

### Cold start and rule-based baseline

Until a usable model for that exact service ID is loaded, FaultScope uses the rule-based baseline. Its default thresholds are CPU `80%`, memory `85%`, error rate `10%`, and P95 latency `2000 ms`; these are configurable. Any triggered rule marks the record anomalous. Rule results have `anomaly_score: null` and include the triggered rules in `detection_metadata`.

### Per-service Isolation Forest

Run `scripts/train_anomaly_model.py` after collecting a baseline. Training is explicit; it does not happen automatically on API startup or on each telemetry request. The command:

1. Selects records for the requested service and time window.
2. Orders them chronologically and fits on the earliest 80%.
3. Holds out the newest 20% and records the model's anomaly rate on those records.
4. Runs a separate synthetic multi-metric stress probe.
5. Persists model, scaler, service ID, windows, training statistics, and evaluation metadata in a versioned artifact.

At least `MIN_TRAINING_SAMPLES` records are required in the *fitting portion*, plus a non-empty holdout. The holdout is assumed to be normal because this phase has no ground-truth labels. The stress probe is only a smoke check; neither is a labeled benchmark or an accuracy guarantee. Train on a known-good baseline whenever possible.

Isolation Forest's `predict()` result is the anomaly decision. The normalized `anomaly_score` uses `1 / (1 + exp(decision_function / 0.1))`: values below the model's decision boundary (`decision_function < 0`) score above `0.5`, and more negative values score higher. It is a relative indicator in `[0, 1]`, not a probability or calibrated confidence. The fixed transform avoids clipping every score outside the training sample's min/max to exactly `0` or `1`. Do not describe a score of `0.9` as a 90% chance of failure.

### Incident lifecycle

When an anomaly is detected, FaultScope checks for an active incident for the service. If one exists, it updates evidence and the count rather than opening another incident. Severity is calculated in a dedicated service and can escalate as stronger evidence arrives; an explicit manual severity update remains possible. Incidents can be `open`, `investigating`, or `resolved`. Resolving an incident does not erase its history; a later anomaly may open a new active incident.

## Run the complete simulated Phase 1 example

### 1. Start FaultScope

From the repository root, with Docker Desktop running:

```powershell
docker compose up -d --build
```

Wait for readiness:

```powershell
Invoke-RestMethod http://localhost:8000/health
```

Expected:

```json
{"status":"ready","database":"available"}
```

Open Swagger UI at <http://localhost:8000/docs> if you want to inspect the request/response schemas.

### 2. Run the end-to-end demo

The supported repeatable demo runs inside the API container so model training uses the same database and model directory as inference:

```powershell
docker compose exec api python scripts/run_phase1_demo.py
```

The script creates a uniquely scoped `payment-service` in a `phase1-demo-*` environment, then:

1. Sends enough below-threshold, deterministic baseline records through the public telemetry API.
2. Trains and evaluates a per-service Isolation Forest from the stored history.
3. Reloads and verifies that exact service's model through the detector APIs.
4. Sends a normal sample and verifies it is classified as normal by the loaded ML model.
5. Sends two controlled, strongly abnormal samples.
6. Verifies both are returned as Isolation Forest anomalies.
7. Retrieves the incident and verifies both anomalies were attached to one active incident.

Successful output is JSON containing the service ID, model path, anomaly IDs, incident ID, severity, and `incident_anomaly_count: 2`. IDs and model directory names vary by run. The script exits with an error if an acceptance assertion fails.

**Data is intentionally retained.** The service, telemetry, anomalies, incident, and model artifact remain in the selected local environment for inspection. Running the script again creates another uniquely named service. To remove one demo service and its database rows after inspection, use its printed ID:

```powershell
$serviceId = "PASTE_THE_PRINTED_SERVICE_UUID_HERE"
Invoke-RestMethod -Uri "http://localhost:8000/api/v1/services/$serviceId" -Method Delete
```

Service deletion does not remove model artifacts. Keep them for inspection or remove the corresponding versioned model directory and pointer files manually only if you intentionally want to discard that model.

### 3. Inspect the generated results

Replace the ID below with the one printed by the demo:

```powershell
$serviceId = "PASTE_THE_PRINTED_SERVICE_UUID_HERE"
Invoke-RestMethod "http://localhost:8000/api/v1/services/$serviceId/stats"
Invoke-RestMethod "http://localhost:8000/api/v1/anomalies/$serviceId?anomalies_only=true&limit=10"
Invoke-RestMethod "http://localhost:8000/api/v1/incidents/?service_id=$serviceId&status=open"
Invoke-RestMethod "http://localhost:8000/api/v1/anomalies/detectors/info?service_id=$serviceId"
```

Expected evidence:

- Detector status reports `ml_based.trained: true` and the matching `service_id`.
- Anomaly results identify `model_name: "isolation_forest"`, `is_anomaly: true`, a non-null relative score, and feature/detector metadata.
- Exactly one active incident is returned for this service, with `meta.anomaly_count: 2`.

## Run tests safely

Unit tests do not need a database:

```powershell
python -m pytest -q tests/unit
```

The PostgreSQL integration tests are deliberately skipped unless `TEST_DATABASE_URL` is explicitly set. Use a disposable database container rather than the persistent FaultScope Compose volume:

```powershell
docker run --rm -d --name faultscope-v01-test-db `
  -e POSTGRES_USER=faultscope_test `
  -e POSTGRES_PASSWORD=faultscope_test `
  -e POSTGRES_DB=faultscope_test `
  -p 55432:5432 postgres:16-alpine

$env:TEST_DATABASE_URL = "postgresql://faultscope_test:faultscope_test@localhost:55432/faultscope_test"
python -m pytest -q
```

The full suite includes `tests/integration/test_v01_acceptance.py`, which exercises training, artifact reload for the right service, normal inference, abnormal inference, persisted anomaly results, incident retrieval, and deduplication. It also runs the existing rule-based incident/rollback integration tests.

When testing is complete, clear the variable and stop the disposable container:

```powershell
Remove-Item Env:TEST_DATABASE_URL
# --rm removes the disposable container when it stops.
docker stop faultscope-v01-test-db
```

Do not use the normal FaultScope database for integration tests. Do not run `docker compose down -v` unless you intentionally want to permanently erase the development database volume. To stop the normal app while keeping its data, use:

```powershell
docker compose stop
```

## Connect Prometheus / OpenTelemetry Demo telemetry

The optional adapter queries Prometheus and posts the result into the same normalized telemetry API. It does not need to change the ML, database, or incident pipeline.

### Important: inspect the actual source first

OpenTelemetry Demo metric names, labels, temporality, export interval, and available resource metrics can change by Demo version and configuration. CPU and memory percentages are especially deployment-dependent: raw CPU seconds or memory bytes are **not** percentages. Therefore the example query file contains placeholders and the adapter refuses to run until all five expressions are replaced with verified PromQL.

Before configuring the adapter:

1. Start the OpenTelemetry Demo using the Compose instructions for the Demo version you selected. Its observability stack typically exposes Prometheus on port `9090`; verify the actual port in that Compose setup.
2. Generate normal traffic and inspect Prometheus's metric browser/Graph page at <http://localhost:9090/graph> (or the configured host/port). Confirm the exact service label key/value and the available metric names.
3. Determine whether the source metrics are counters, gauges, or histograms. Use counter rates over an explicit window for request/error rates; compute error percentage as errors divided by total requests; compute P95 from histogram buckets and convert seconds to milliseconds where needed.
4. Define CPU and memory percentages using the monitored container/process resource limit that matches the intended meaning. Do not divide by host capacity unless host-relative percentage is the intended FaultScope feature.
5. Ensure each query filters the exact service and aggregates to exactly one value. Verify values and units in Prometheus before sending them to FaultScope.

PromQL patterns only (replace metric and label names after inspection):

```promql
# Requests per second from a counter
sum(rate(<request_counter>{<service_label>="<service_value>"}[5m]))

# Error percentage; use the actual error label/value and a safe zero-traffic policy
100 * sum(rate(<request_counter>{<service_label>="<service_value>",<error_label>="<error_value>"}[5m]))
    / clamp_min(sum(rate(<request_counter>{<service_label>="<service_value>"}[5m])), 1e-9)

# P95 in milliseconds, if the source histogram is measured in seconds
1000 * histogram_quantile(0.95,
    sum by (le) (rate(<latency_bucket>{<service_label>="<service_value>"}[5m])))
```

These are templates, not guaranteed OpenTelemetry Demo metric names. Validate the resulting CPU/memory and request/error/latency values before enabling continuous collection.

### Configure and run the adapter

Register the monitored service in FaultScope and save its returned UUID:

```powershell
$service = Invoke-RestMethod -Uri "http://localhost:8000/api/v1/services/" `
  -Method Post -ContentType "application/json" `
  -Body '{"service_name":"checkout","environment":"local","status":"healthy"}'
$serviceId = $service.id
```

Copy the template and edit all five PromQL expressions using metrics and labels you actually observed:

```powershell
Copy-Item scripts/prometheus_queries.example.json scripts/prometheus_queries.json
```

Each query value must include the `{service_name}` placeholder inside the service label filter. The adapter substitutes the provided service name as an escaped PromQL string. Configure these fields in normalized units: `cpu_usage_percent`, `memory_usage_percent`, `request_rate`, `error_rate_percent`, and `p95_latency_ms`.

Run one collection cycle first:

```powershell
python scripts/prometheus_to_faultscope.py `
  --prometheus-url http://localhost:9090 `
  --faultscope-url http://localhost:8000/api/v1 `
  --service-id $serviceId `
  --service-name checkout `
  --query-config scripts/prometheus_queries.json `
  --once
```

The command must run from the FaultScope project environment with its Python dependencies installed. It will refuse a missing series, multiple series, non-finite values, invalid units/ranges, or an API error; a failed query cycle does not send a partial telemetry record. Verify the saved record and its detection:

```powershell
Invoke-RestMethod "http://localhost:8000/api/v1/telemetry/$serviceId/latest?count=1"
Invoke-RestMethod "http://localhost:8000/api/v1/anomalies/$serviceId?anomalies_only=false&limit=1"
```

Only after a successful one-shot check, run continuous polling by removing `--once`; the default interval is 60 seconds and may be changed with `--interval-seconds`. Prometheus and FaultScope must both be reachable from the machine/container where the script is running. For example, from inside a Docker container, `localhost` refers to that container, not Windows; use the appropriate Compose service name or `host.docker.internal` as applicable.

## API reference for Phase 1

- Health: `GET /health`, `GET /live`
- Services: `POST/GET /api/v1/services/`, `GET/PATCH/DELETE /api/v1/services/{service_id}`
- Telemetry: `POST /api/v1/telemetry/`, `GET /api/v1/telemetry/{service_id}`, `GET /api/v1/telemetry/{service_id}/latest`
- Anomalies: `GET /api/v1/anomalies/{service_id}`, `GET /api/v1/anomalies/detectors/info?service_id=...`, `POST /api/v1/anomalies/detectors/reload?service_id=...`
- Incidents: `GET /api/v1/incidents/`, `GET /api/v1/incidents/{incident_id}`, `PATCH /api/v1/incidents/{incident_id}`

See the interactive API documentation at <http://localhost:8000/docs> for complete request parameters and schemas.
