# FaultScope Problems and Fix Report

**Review date:** 2026-12-07  
**Scope:** v0.1 project brief, Markdown guides and milestone notes, API and service code, database models/migrations, telemetry schemas, ML model handling, Docker Compose configuration, and tests.

The project brief describes a larger future AIOps platform. The current v0.1 acceptance path is normalized telemetry → persistence → anomaly detection → incident creation and retrieval. This report records the original high- and medium-priority fixes and a subsequent read-only audit. That re-audit found additional edge cases that remain open; they are clearly separated from the completed fixes below.

## Executive summary

The v0.1 pipeline previously had high-priority gaps: anomalies did not create or expose incidents, and route exceptions could be rewritten by the database dependency. Those were fixed earlier. The medium-priority findings from the previous audit were also addressed. A fresh read-only review found further operational and edge-case issues, recorded below as open rather than claiming the codebase is issue-free.

Telemetry, anomaly results, and incident updates now share a transaction. Models are selected by service, model artifacts are published through atomic pointers, old databases are adopted only after schema checks, and Compose reports API readiness based on PostgreSQL connectivity. The existing persistent PostgreSQL database was validated and adopted without deleting its data; separate temporary databases were used for tests.

## High-priority problems fixed

### 1. Anomalies did not become incidents

**Problem and cause**

`AnomalyService` persisted an `AnomalyResult` and returned it. There was no incident service call from detection and no incident router registered in FastAPI. The incident database model and schemas existed but were unused.

**Effect**

The central v0.1 flow stopped at anomaly detection: no incident was created or queryable through the API. Deduplication, severity, and incident lifecycle behavior were missing.

**Fix**

- Added `app/services/incident_service.py` for incident creation, active-incident deduplication, filtering, and lifecycle updates.
- Added `app/services/incident_severity.py`. ML scores use configured severity thresholds; rule-based results use triggered-rule count because they have no score. This is a severity mapping, not probability calibration.
- Connected anomaly detection to incident creation/update.
- Deduplicated active incidents (`open` and `investigating`) per service. The service row is locked during create/update so concurrent anomaly requests for the same service are serialized on PostgreSQL.
- Repeated evidence updates count, last-seen time, latest anomaly reference, and detector metadata. Severity can escalate but not decrease while the incident remains active.
- Registered `GET /api/v1/incidents/`, `GET /api/v1/incidents/{incident_id}`, and `PATCH /api/v1/incidents/{incident_id}`.
- Resolution records `resolved_at`; reopening clears it.

**Validation**

The PostgreSQL-backed integration test posts anomalous telemetry, checks deduplication, exercises list/update/resolution routes, and verifies a new incident is created after the previous incident is resolved.

### 2. Database dependency rewrote normal route errors

**Problem and cause**

`get_database_session` caught exceptions around `yield`. FastAPI propagates endpoint exceptions through yielded dependencies during teardown, so expected errors such as 400, 404, and 409 could be changed into `503 Database service unavailable`. The dependency also advanced a temporary generator, risking premature session closure, and could reference an unassigned session during cleanup.

**Effect**

Clients received incorrect responses for ordinary validation and missing/duplicate-resource cases, and session lifetime was not reliably request-scoped.

**Fix**

The dependency now retains the `get_db()` generator for the whole request and closes it in `finally`. Only session acquisition errors map to 503; route exceptions propagate unchanged.

**Validation**

Unit tests verify 400/404/409 exceptions propagate and acquisition failures map to 503 with generator cleanup.

### 3. Detection failures could be reported as success or leave partial data

**Problem and cause**

Telemetry was committed before detection. Detection errors were logged and swallowed, which could return success with telemetry but no anomaly/incident. Model initialization also occurred outside the guarded detection block.

**Effect**

Callers could not distinguish successful end-to-end processing from a detector failure, and the database could contain a partial pipeline result.

**Fix**

- Telemetry ingestion supports a caller-owned transaction.
- The route flushes telemetry without committing; anomaly persistence and incident changes join the same transaction.
- Detection/incident failures roll back the transaction and return an error stating telemetry was not stored.
- Model construction and detection run inside the guarded processing block.

**Validation**

The integration test forces detection to fail, expects HTTP 500, and verifies the telemetry row was rolled back.

### 4. Docker build context included local-only files

**Problem and cause**

The Dockerfile copied the full context and no `.dockerignore` existed. `.gitignore` does not filter Docker build contexts, so local virtual environments, caches, and `.env` files could be included, making builds slow and risking local configuration exposure.

**Fix**

Added `.dockerignore` exclusions for environment files, virtual environments, Git data, Python caches, and test/build artifacts. Model artifacts remain available to the image as required. The report is explicitly unignored in `.gitignore` so it can be tracked.

**Security note**

Private environment files and serialized model binaries were not opened or inspected. The issue was that Docker could include local files, not a claim that a specific secret was present.

## Previously identified medium-priority problems fixed

### 1. A model trained for one service could score another service

**Problem and cause**

Training data is filtered by service and saved with that service ID, but inference previously resolved one global `latest` model without checking its training service. Retraining for one service could replace the model used by all services.

**Effect**

A service could be scored against another service's traffic distribution, and model availability depended on whichever service trained most recently.

**Fix**

- Inference resolves model artifacts by service ID and verifies the model metadata matches that ID.
- Versioned model directories are immutable; service-specific and global JSON pointers are published with a same-directory temporary file and `os.replace` only after artifacts are written.
- Legacy model directories remain discoverable only when their metadata identifies the requested service.
- A missing, corrupt, or mismatched model falls back to the rule-based detector instead of applying another service's model.
- The shared detector cache is keyed by model root and service ID, fingerprints metadata/model/scaler artifacts, and supports explicit reload/invalidation.

**Validation**

`tests/unit/test_ml_model_artifacts.py` covers service matching, pointer publication, corrupt/missing artifacts, and legacy compatibility. The full suite passed after these changes.

### 2. Non-finite and extreme telemetry values could break detection; some unknown-service queries returned empty results

**Problem and cause**

NaN/infinity were not rejected consistently, and extreme finite metrics could overflow when ML libraries narrowed data to `float32`. `get_latest_telemetry`, `count_telemetry`, and `count_anomalies` did not check that the service existed.

**Effect**

Invalid telemetry could fail during detection after passing request validation. Unknown service IDs could look like valid empty results instead of returning the project’s service-not-found response.

**Fix**

- Pydantic rejects non-finite metric values.
- `request_rate` and `p95_latency_ms` now have a documented, generous upper contract limit of `1e12`; `app/core/telemetry_limits.py` is the shared source for the limits.
- Feature extraction uses `float64`, rejects non-finite numbers, negative metrics, and values outside the same metric ranges. This also protects training/direct extractor callers that bypass the API schema.
- Latest telemetry and both telemetry/anomaly count methods validate service existence before querying, allowing the existing API error mapping to return 404.

**Effect on clients**

Telemetry with `request_rate` or `p95_latency_ms` above `1e12` is now invalid and must be corrected or handled upstream. The limit is intentionally far above normal service telemetry while avoiding unsafe ML inputs.

**Validation**

Unit tests cover NaN/infinity, maximum accepted and rejected finite values, feature extraction through all entry points, and missing-service behavior.

### 3. Model artifact loading and publication were inefficient and fragile

**Problem and cause**

The API could deserialize artifacts repeatedly, paths depended on the process working directory, and replacing a shared `latest` directory in place could expose partial files to concurrent inference. Corrupt artifacts could interrupt requests.

**Effect**

Repeated disk I/O increased request cost; training and inference from different working directories could use different model locations; concurrent reloads could observe incomplete artifacts.

**Fix**

- Model paths resolve relative to the repository root (or an explicitly configured absolute directory); the training script also resolves project imports and `.env` relative to the project root.
- Models are written to immutable versioned directories, and JSON pointers are atomically replaced after all artifacts are complete.
- A fingerprinted shared detector cache avoids repeated deserialization and refreshes after artifacts change or an explicit reload.
- Invalid metadata/artifacts are logged and treated as unavailable, allowing rule-based fallback.
- Older `*_latest` directory layouts remain readable for compatibility.

**Validation**

Artifact and loader unit tests passed as part of the full suite.

### 4. Existing database schema changes had no migration workflow

**Problem and cause**

Startup used `Base.metadata.create_all()`, which creates missing tables but does not evolve existing tables. Alembic was present as a dependency but had no configuration or migration history.

**Effect**

Model changes could leave existing databases silently out of date. Blindly marking an old database migrated could also skip required tables, columns, constraints, or indexes.

**Fix**

- Added `alembic.ini`, `migrations/env.py`, and the `0001_current_schema` baseline migration.
- Startup applies Alembic migrations. Empty databases receive the baseline schema.
- An unversioned database is adopted only after required tables, columns, compatible types/nullability, primary keys, unique constraints, foreign keys, check constraints, and expected indexes are validated. Partial/incompatible schemas are rejected before stamping; extra tables/columns/indexes are left untouched.
- PostgreSQL’s `FLOAT` / `double precision` alias is normalized during validation. The first check against the existing database exposed this alias mismatch; it was corrected. The initial failed check made no schema changes.
- The baseline downgrade deliberately refuses to drop application data.

**Validation**

A fresh isolated database migrated to revision `0001_current_schema`. The existing persistent database passed complete legacy-schema validation and `init_db()` adoption. The database volume was preserved; only the Alembic revision metadata was added to record the validated baseline.

### 5. Readiness, CORS, and Compose defaults were unsafe or misleading

**Problem and cause**

`/health` always returned healthy, even if PostgreSQL was unavailable; Compose had no API health check. CORS allowed all origins together with credentials. Compose hard-coded a password, enabled SQL debug echo, and used reload in its default container command.

**Effect**

Orchestrators could route traffic to an API that could not process requests, browser credentials could be exposed to untrusted origins, and the default Compose setup looked more production-ready than it was.

**Fix**

- `/health` now executes `SELECT 1` and returns 503 on database failure. `/live` is a separate process liveness endpoint.
- Compose checks `/health` and defaults `DEBUG` to false. The base API command no longer enables Uvicorn reload; the image’s models directory remains mounted for local training artifacts.
- The PostgreSQL password is configurable with `FAULTSCOPE_POSTGRES_PASSWORD`; the existing local-only fallback is retained to avoid unexpectedly changing credentials for an existing volume. A password override does not change the role password already stored in a persistent PostgreSQL volume.
- `CORS_ORIGINS` is an explicit comma-separated origin list, empty by default; credentials default to false. Configuration validation rejects wildcard origins when credentials are enabled.
- Compose is documented as local development configuration, not a production deployment recipe.

**Validation**

Unit tests cover healthy/unavailable readiness, liveness, CORS defaults, origin parsing, and wildcard/credentials rejection. Docker Compose reported the API healthy, and live requests returned `{"status":"ready","database":"available"}` and `{"status":"alive"}`.

### 6. README and milestone notes contradicted the implemented API

**Problem and cause**

`README.md` referred to a missing `.env.example`, described APIs as future work even though they existed, documented the old health response, and did not explain the actual Compose/data-retention behavior. The Milestone 3 summary and quickstart also claimed detection failures did not block ingestion and described incident management as a future milestone.

**Effect**

Following the README setup could fail immediately, and users could expect a successful telemetry response even though the current transactional behavior correctly fails and rolls back on detection errors.

**Fix**

- Updated `README.md` with working optional configuration, current API routes, readiness/liveness semantics, CORS and telemetry limits, current project status, and the difference between `docker compose stop`, `down`, and destructive `down -v`.
- Corrected the Milestone 3 summary and quickstart to describe transactional failures, per-service model fallback, incident support, and the actual future roadmap.
- Milestone 1 and 2 documents are historical milestone snapshots; their “next milestone” sections describe what was planned at that time, not current project status. `README.md` is the current overview.

**Validation**

Documentation was checked against the current routes, Compose configuration, schemas, and service behavior. Compose configuration validation passed.

## Findings from the post-fix re-audit (resolved)

These findings were initially recorded as unresolved. All 11 have now been fixed; focused regression tests cover the behavioral findings. Detailed causes, impacts, remediations, and final validation are recorded at the end of this report.

### 1. Database outages are not consistently returned as service-unavailable errors — Fixed

**Severity: Medium | Confidence: High**

`get_database_session` catches errors while creating/advancing the session generator, but SQLAlchemy sessions acquire connections lazily. `get_db()` can yield successfully while PostgreSQL is already unreachable; a later query fails inside the route and most routes map that exception to HTTP 500. Telemetry persistence has a separate misclassification: `TelemetryService.ingest_telemetry` catches every flush/commit exception and wraps it in `InvalidTelemetryException`, which `POST /api/v1/telemetry/` maps to HTTP 400.

**Effect:** clients can treat a transient infrastructure outage as invalid input and may not retry correctly. The readiness endpoint reports the database outage, but normal API responses still use inconsistent status codes.

**References:** `app/database/connection.py:57-61`, `app/api/dependencies.py:23-35`, `app/services/telemetry_service.py:86-99`, `app/api/routes/telemetry.py:92-103`, and the generic error handlers in the other routes.

### 2. Uppercase but valid service UUIDs can make trained models undiscoverable — Fixed

**Severity: Medium | Confidence: High**

The training CLI accepts a UUID as an unnormalized string. That spelling is stored in model metadata and hashed to create the service pointer. At inference, service UUIDs are stringified from Python/PostgreSQL UUID objects in canonical lowercase form. The pointer hash and exact metadata comparison then differ for an uppercase CLI UUID, so `get_model_path_for_service` misses the trained artifact and inference silently uses the rule-based fallback.

**Effect:** training reports success, but the trained model is not used for that service when its UUID was supplied in uppercase.

**References:** `scripts/train_anomaly_model.py:103-114`, `app/ml/model_loader.py:42-53`, and `app/ml/model_loader.py:186-204`.

### 3. Explicit `source: null` passes request validation but violates the database schema — Fixed

**Severity: Low | Confidence: High**

`TelemetryRecordCreate.source` is `Optional[str]`, so Pydantic accepts explicit JSON `null`; the ORM column is `nullable=False`. The service forwards `None` to the insert. The flush fails, is wrapped as `InvalidTelemetryException`, and the route returns 400. Omitting `source` works because the schema default is `"api"`.

**Effect:** two superficially equivalent “no source” requests behave differently: omission succeeds while explicit `null` fails as a persistence error.

**References:** `app/schemas/telemetry.py:66-70`, `app/database/models/telemetry.py:67-71`, `app/services/telemetry_service.py:74-99`.

### 4. Time-range query filters accept timezone-naive timestamps — Fixed

**Severity: Low | Confidence: High**

Telemetry ingestion explicitly requires timezone-aware timestamps, but telemetry and anomaly query routes parse filters with `datetime.fromisoformat` and do not reject naive values. Their query schemas also have no timezone validator. PostgreSQL compares these against `TIMESTAMPTZ` columns using the database session timezone, so a filter without an offset can select different records in deployments with different timezone settings.

**Effect:** identical API filters can have environment-dependent time-range semantics.

**References:** `app/api/routes/telemetry.py:137-161, 240-263`, `app/api/routes/anomalies.py:54-79, 124-148`, `app/schemas/telemetry.py:86-99`, and `app/schemas/anomaly.py:56-69`.

### 5. Valid `random_state=0` is replaced by the default seed — Fixed

**Severity: Low | Confidence: High**

`IsolationForestDetector.__init__` selects configuration values with `value or default`. Since zero is a valid random seed, `IsolationForestDetector(random_state=0)` becomes the configured default (42 in the current settings). A direct runtime check confirmed this.

**Effect:** explicitly requested deterministic training does not use the requested seed, and reported model parameters may not match caller intent.

**Reference:** `app/ml/detectors/isolation_forest.py:51-54`.

### 6. Detector status can report an unusable/corrupt model as available — Fixed

**Severity: Low | Confidence: High**

`list_service_models()` sets `available` based only on whether `model.joblib` and `scaler.joblib` exist. It does not verify that they can be deserialized or used. `get_detector_info()` trusts this flag when reporting availability for any service. A runtime check with present but invalid artifact files returned `available: true`, although actual loading fails and inference falls back to rules.

**Effect:** the detector-info API can tell operators that ML is available when the model cannot load.

**References:** `app/ml/model_loader.py:262-285`, `app/services/anomaly_service.py:323-335`.

### 7. The training CLI rejects the supported contamination boundary — Fixed

**Severity: Low | Confidence: High**

The CLI help describes an upper bound of `0.5`, and scikit-learn accepts `contamination=0.5`, but validation uses `args.contamination < 0.5`. The valid boundary is rejected before training.

**Effect:** callers cannot use the documented maximum supported contamination value.

**Reference:** `scripts/train_anomaly_model.py:165-178`.

### 8. Compose comment names the wrong password override variable — Fixed

**Severity: Low | Confidence: High**

`docker-compose.yml:7` tells users to override `POSTGRES_PASSWORD`, while the actual interpolation at lines 8 and 29 uses `FAULTSCOPE_POSTGRES_PASSWORD`. The README names the actual variable, but a user following the Compose comment alone will silently keep the local fallback password.

**Effect:** the comment can lead to a false assumption that the database password was changed.

### 9. Compose password interpolation requires URL-safe characters — Fixed

**Severity: Low | Confidence: High**

Compose interpolates `FAULTSCOPE_POSTGRES_PASSWORD` directly into a PostgreSQL URL. A reserved character such as `@` is parsed as URL syntax unless percent-encoded. A runtime check confirmed that a sample `p@ss` value parses as password `p` and changes the host to `ss@postgres`. The README warns users to use URL-safe characters, so there is a workaround, but Compose does not safely support arbitrary password strings.

**Reference:** `docker-compose.yml:29`.

### 10. Setup verification prints part of the database URL — Fixed

**Severity: Low | Confidence: High**

`verify_setup.py:42` prints the first 50 characters of `DATABASE_URL`. Standard PostgreSQL URLs place username and password near the beginning, so this prefix can expose credentials in terminal history or shared CI logs.

**Effect:** running a diagnostic script can leak database credentials even though the environment file itself is not displayed.

### 11. Startup migration can race if multiple API instances initialize the same database — Fixed

**Severity: Deployment risk | Confidence: Medium**

`init_db()` reads the current Alembic heads and then stamps/upgrades without a database-level migration lock. Two instances starting simultaneously against a fresh or unversioned database can both observe no revision and attempt the same DDL/stamp operations. The supplied Compose configuration runs one API container, so this is not a failure in the current single-instance setup; migrations should be serialized before scaling API replicas or workers.

**Reference:** `app/database/connection.py:236-255`.

## Lower-priority findings still open

These additional findings are either later hardening work or explicitly outside the v0.1 implementation.

1. **Service deletion cost:** ORM relationship cascades may load/delete large telemetry histories through the ORM. For high-volume production data, consider database-side cascade behavior, partitioning, retention, or asynchronous deletion.
2. **Smoke-test maintenance:** `test_milestone2.ps1` uses a fixed service/environment and can conflict on repeated runs. The v0.1 acceptance and demo flows use isolated or unique service identities instead.
4. **Source-specific Prometheus mapping requires operator verification:** a configurable Prometheus adapter now polls five explicit PromQL expressions and sends normalized telemetry. Metric names, resource labels, CPU/memory denominators, and units vary by OpenTelemetry Demo version, so no default mapping is assumed; a live source still needs its observed queries configured and exercised.
5. **Production hardening remains out of scope:** authentication/authorization, rate limiting, secret management, deployment-specific CORS configuration, and production operational policies are not supplied by this local-development project configuration.

## Validation performed

- `docker compose config --quiet` passed.
- `python -m compileall -q app migrations scripts tests` passed.
- Docker API image build passed.
- Before the final re-audit remediation, the Docker-backed suite had **75 passed**, with one existing Pydantic warning that `model_name` conflicts with the protected `model_` namespace.
- Fresh isolated database migration reached `0001_current_schema`.
- Existing persistent PostgreSQL schema passed complete legacy-schema validation and Alembic adoption. The PostgreSQL volume and application rows were not reset or deleted.
- Compose API and PostgreSQL containers reached healthy status; readiness and liveness endpoints returned the expected responses.
- After validation, both Compose containers were stopped with `docker compose stop`; the named database volume was preserved. The temporary `faultscope_test` and `faultscope_migration_test` databases were dropped.
- The follow-up audit used disposable Docker one-off checks to confirm the newly listed input, UUID, random-seed, model-status, and URL-parsing edge cases; it did not start Compose services or change database contents.
- Private environment files and serialized model binaries were not inspected.

## Final re-audit remediation (2026-12-07)

The following changes close every finding listed in the post-fix re-audit above. The report records both the cause and the effect so the issue history remains useful after the code changes.

### 1. Database outages now return HTTP 503

**Cause:** SQLAlchemy sessions connect lazily, and route-level catch-all handlers translated database failures into generic 500 responses. Telemetry persistence also caught every exception and wrapped it as `InvalidTelemetryException`, making a connection outage look like invalid client input (400).

**Impact:** clients could not reliably distinguish infrastructure failures from bad requests or use retry behavior appropriately.

**Fix:** `get_database_session` now forces connection acquisition before route execution, where connection failures are returned as 503. A shared classifier recognizes SQLAlchemy operational/interface/disconnection/pool-timeout failures and invalidated DBAPI connections; route handlers use it before their generic 500 fallback, including telemetry detection/persistence paths. `TelemetryService` now rolls back and re-raises persistence exceptions instead of misclassifying them as invalid telemetry.

**Regression coverage:** tests cover lazy connection failure, failures during route queries, and telemetry persistence failures. Existing 404/400/409 route exceptions remain unchanged.

### 2. Service UUIDs are canonicalized for model artifacts

**Cause:** uppercase UUID text supplied to the training script was persisted and hashed differently from the lowercase UUID returned by PostgreSQL at inference time.

**Impact:** training could succeed while inference failed to discover the model and silently fell back to the rule-based detector.

**Fix:** the training CLI parses UUIDs and stores their canonical representation. `ModelLoader` canonicalizes metadata, service-pointer hashes, service lookup, and model listings, so equivalent UUID spellings resolve to the same artifact.

**Regression coverage:** a model saved using an uppercase UUID is discoverable and loadable through both spellings, and its metadata contains the canonical UUID.

### 3. Explicit null telemetry sources are rejected at the API boundary

**Cause:** `source` was optional in the request schema even though the PostgreSQL column is non-nullable; omission used the default but explicit JSON `null` reached the database.

**Impact:** equivalent missing-source requests had inconsistent outcomes, and the null case failed during persistence rather than validation.

**Fix:** `TelemetryRecordCreate.source` is now a non-nullable `str` with the existing `"api"` default. An explicit null is rejected by Pydantic before any database write.

**Regression coverage:** schema validation rejects `source: null` while the default remains available when the field is omitted.

### 4. Telemetry and anomaly filters require timezone-aware timestamps

**Cause:** query routes accepted ISO timestamps without offsets, while persisted timestamps are timezone-aware. PostgreSQL therefore interpreted the same filter relative to its session timezone.

**Impact:** time-range results could vary between deployments.

**Fix:** both route parameter types use Pydantic `AwareDatetime`, and both query schemas also validate offsets for callers outside the HTTP routes. Naive filters now receive normal request-validation errors (422) and cannot reach the database comparison.

**Regression coverage:** direct schema tests reject naive start/end filters and accept aware timestamps; API tests verify rejection for telemetry and anomaly queries.

### 5. Isolation Forest preserves `random_state=0`

**Cause:** detector defaults used truthiness (`value or default`), treating the valid seed zero as absent.

**Impact:** requested reproducible training could silently use a different seed.

**Fix:** contamination, estimator count, and random-state defaults now apply only when their values are `None`.

**Regression coverage:** the detector retains an explicitly supplied zero seed.

### 6. Detector availability reflects successful artifact loading

**Cause:** status previously checked only whether two artifact filenames existed.

**Impact:** corrupt or incompatible serialized model files could be advertised as available even though inference would fall back to rules.

**Fix:** per-service status now attempts the same model-loading path used by inference and reports unavailable on any load failure. This check includes legacy `*_latest` model directories as well as versioned artifacts.

**Regression coverage:** corrupt artifacts report unavailable; valid legacy artifacts remain loadable and report available.

### 7. The CLI accepts the supported contamination maximum

**Cause:** validation used a strict upper bound (`< 0.5`) despite the documented and scikit-learn-supported maximum of `0.5`.

**Impact:** callers could not use a valid documented configuration.

**Fix:** the CLI accepts values satisfying `0 < contamination <= 0.5`.

**Regression coverage:** invoking the CLI with `--contamination 0.5` reaches the training call.

### 8. Compose documents the actual password override

**Cause:** the comment referred to `POSTGRES_PASSWORD`, while Compose interpolation uses `FAULTSCOPE_POSTGRES_PASSWORD`.

**Impact:** users following only the comment could believe they had overridden the password when the fallback remained active.

**Fix:** the comment now names `FAULTSCOPE_POSTGRES_PASSWORD`, matching the variable used by both services.

### 9. Compose safely supports reserved characters in passwords

**Cause:** Compose interpolated the password directly into a URL, where characters such as `@`, `:`, `/`, and `%` have URL syntax.

**Impact:** valid database passwords could be parsed as a different host or credential.

**Fix:** Compose now passes a URL without an embedded password and supplies `DATABASE_PASSWORD` separately. `Settings.resolved_database_url` builds the SQLAlchemy URL with its URL API, which escapes the password correctly. The README documents this behavior and the existing-volume password caveat.

**Regression coverage:** a password containing reserved URL characters round-trips through the resolved URL with the correct host and database.

### 10. Setup verification no longer prints connection strings

**Cause:** `verify_setup.py` printed a prefix of `DATABASE_URL`, which commonly includes the username and password.

**Impact:** diagnostic output could disclose credentials in terminal history or shared logs.

**Fix:** the script reports only the database driver, never the URL, host, username, or password.

**Regression coverage:** captured verification output is checked to ensure a test credential is absent.

### 11. Startup migrations are serialized across API instances

**Cause:** concurrent instances could read the same Alembic state and attempt the same migration or schema adoption simultaneously.

**Impact:** scaled startup against a fresh or legacy database could race on DDL or revision stamping.

**Fix:** `init_db()` acquires a transaction-scoped PostgreSQL advisory lock before reading migration state and holds it through Alembic stamping/upgrading on the same transaction.

**Regression coverage:** a unit test verifies the lock is acquired before Alembic upgrade. Two concurrent Docker startup-migration invocations against a disposable PostgreSQL database completed and left the database at `0001_current_schema`.

### Final validation

- `docker compose config --quiet` passed.
- `python -m compileall -q app migrations scripts tests` passed.
- Docker-backed unit tests: **87 passed**, with one existing Pydantic warning about the protected `model_` namespace.
- Full Docker-backed suite, including the PostgreSQL integration test against a disposable PostgreSQL container: **89 passed**, with the same existing warning.
- Two concurrent `init_db()` runs against an isolated temporary database completed; Alembic reported `0001_current_schema` afterward.
- The temporary PostgreSQL container was stopped and removed. The existing FaultScope API/PostgreSQL Compose containers remained stopped, and the named PostgreSQL volume was preserved. No `docker compose down -v` command was run.
- `.env` and `.env.example` contents were not inspected.

## v0.1 completion work (2026-12-07)

The following gaps were identified after the earlier audits. They affected whether the project could demonstrate the v0.1 Definition of Done, not just whether individual modules existed.

### 1. The model training workflow had no independent validation

**Problem:** the training command fitted Isolation Forest to every row in the requested window and reported only in-sample statistics. It provided no time-separated holdout and no controlled abnormal probe, so the project could not even perform a basic sanity check that training and inference behaved as intended. Training exceptions were also converted into `sys.exit()` inside the reusable function, making the training workflow difficult to test and compose.

**Project impact:** a model could be published without any evidence about later baseline behavior or its response to a known severe deviation. The earlier milestone report also overclaimed automatic training and a non-blocking detection path.

**Fix:** `scripts/train_anomaly_model.py` now sorts records by timestamp, fits on the oldest 80%, validates on the newest 20%, and records the holdout anomaly rate under an explicit assumed-normal caveat. It also evaluates synthetic multi-metric stress probes and saves the evaluation in model metadata. It requires the configured minimum number of fitting rows, saves only after evaluation succeeds, validates the requested window, and leaves process exit handling to the CLI entry point. These probes are smoke checks, not labeled benchmark results or calibrated performance claims.

**Regression coverage:** unit tests verify chronological splitting, data-shape guards, valid stress-probe bounds, and the evaluation output. The PostgreSQL acceptance test inspects saved validation metadata.

### 2. v0.1 had no single trained-ML-to-incident acceptance scenario

**Problem:** the existing PostgreSQL integration test forced rule-based detection. Training, model persistence, service-scoped loading, abnormal telemetry, incident retrieval, and deduplication were not asserted in one sequence.

**Project impact:** passing tests could give a false sense that the documented Definition of Done worked even if the persisted model could not be loaded for the right service or could not create an incident.

**Fix:** `tests/integration/test_v01_acceptance.py` now uses an isolated PostgreSQL database and exercises service registration, API-ingested normal history, training and model artifact publication, service-specific model reload, normal inference, controlled abnormal telemetry, anomaly retrieval, incident retrieval, and active-incident deduplication. A reusable `scripts/run_phase1_demo.py` provides the same scenario against a deliberately selected local FaultScope environment and prints the IDs needed to inspect or clean up its records.

**Safety:** the integration test is skipped unless `TEST_DATABASE_URL` is explicitly set. The demonstration script leaves its uniquely scoped service, telemetry, incident, and model artifact in the selected environment; it does not delete data implicitly.

### 3. Detector endpoints could not target one service's model

**Problem:** service-specific models already existed internally, but the HTTP detector status and reload endpoints were global-only.

**Project impact:** after training, it was harder to verify that the intended service model—not merely any model artifact—was available and active for inference.

**Fix:** `GET /api/v1/anomalies/detectors/info` and `POST /api/v1/anomalies/detectors/reload` accept an optional `service_id`. The no-parameter behavior remains compatible, while a supplied ID reports or reloads that service's model. Scoped status now reports unavailable when that specific service has no model, even if a different service has one.

**Regression coverage:** a model for service A does not make the service-scoped status for service B report `available: true`.

### 4. Isolation Forest calls did not guard the fixed feature contract

**Problem:** the detector assumed callers always passed a finite two-dimensional five-feature matrix during training and a compatible vector during inference.

**Project impact:** invalid direct callers or malformed inputs could fail inside scikit-learn with less useful errors; training with too few samples or invalid parameters was not rejected at the FaultScope boundary.

**Fix:** detector training and inference now coerce to finite float64 data and validate dimensions/feature count; training requires at least two rows. Contamination and estimator count are validated before model fitting. Model loading also rejects a model/scaler pair unless both artifacts match the five-feature v0.1 contract, allowing inference to fall back to rules rather than fail on an incompatible artifact.

**Regression coverage:** unit tests cover invalid training shapes and sample counts, plus artifacts trained with the wrong feature count. API telemetry remains validated by its Pydantic contract before reaching the detector.

### 5. Prometheus/OpenTelemetry telemetry had no adapter boundary

**Problem:** FaultScope accepted normalized API records only, despite the v0.1 plan to connect the OpenTelemetry Demo through Prometheus.

**Project impact:** a live telemetry source had no supported bridge into the existing API pipeline. Hard-coding unobserved metric names or treating raw CPU/memory values as percentages would have produced incorrect telemetry and misleading detections.

**Fix:** `scripts/prometheus_to_faultscope.py` now polls Prometheus instant queries at one shared evaluation time, requires exactly one result series per configured service/metric, validates all five normalized fields, and sends no partial snapshots. PromQL is supplied via a JSON config and must use `{service_name}` as an equality-label value inside a selector; the adapter rejects a placeholder placed elsewhere. `scripts/prometheus_queries.example.json` intentionally contains unconfigured placeholders rather than guessed mappings.

**Limitation:** the adapter is covered with mocked Prometheus responses, but the OpenTelemetry Demo itself is not part of this repository and its exact running metric names/labels/units were not available for live verification. Configure queries only after inspecting that deployment; see `PHASE_1.md`.

### 6. Phase 1 setup and prior milestone notes were stale

**Problem:** the milestone quick start skipped model training, the milestone summary described detection as non-blocking, and the `.gitignore` Markdown rule would hide the requested phase guide.

**Project impact:** readers could follow a partial rule-only walkthrough, get contradictory expectations about rollback behavior, or fail to include the new guide in version control.

**Fix:** `PHASE_1.md` now describes the API-driven v0.1 flow, test isolation, full example, Prometheus query configuration, units, and cleanup. The milestone quick start points to it as the current source of truth, the old milestone summary has been corrected, and `.gitignore` explicitly allows the Phase 1 guide.

### 7. Normalized Isolation Forest scores saturated at training extrema

**Problem:** the old score transform min-max scaled every inference score against the training score range and clamped it to `[0, 1]`. A score beyond either training extreme became exactly `0` or `1`, causing incident severity to overstate out-of-range observations and discarding the relative distance beyond that range.

**Project impact:** different unseen anomalies could become indistinguishable at score `1.0`, and a score was too tightly coupled to the particular training sample's extrema. This was especially misleading because the score is not a probability.

**Fix:** normalized model scores now use a fixed logistic mapping centered on Isolation Forest's zero decision boundary: `1 / (1 + exp(decision_function / 0.1))`. The existing `predict()` output remains the anomaly decision, raw scores and the training score range remain available as diagnostics, and model info documents the mapping. Existing artifacts remain loadable; the score interpretation changes when served by the updated code. API clients must treat the value as a relative signal, never as probability.

**Regression coverage:** unit tests assert monotonicity, the 0.5 decision-boundary mapping, and that scores outside training extrema remain informative rather than clamping to the endpoints.

### Final validation for this completion work

- `docker build --tag faultscope-v01-validation --file Dockerfile .` passed with the repository's pinned Python 3.11 dependencies.
- Unit suite: **102 passed**, no warnings.
- Full suite against a disposable PostgreSQL 16 container: **105 passed**, no warnings. This includes the trained-model v0.1 acceptance test, incompatible-artifact fallback coverage, and existing database-backed incident tests.
- Started the API image against that disposable database, confirmed `GET /health` returned `ready`, and ran `scripts/run_phase1_demo.py` through the actual HTTP API. It passed model training/evaluation, service-scoped reload, normal inference, two abnormal inferences, incident retrieval, and deduplication (`anomaly_count: 2`).
- Both CLI `--help` commands for the Phase 1 demo and Prometheus adapter completed successfully. Prometheus adapter behavior is unit-tested with mocked responses.
- The disposable PostgreSQL/API containers were stopped and removed. The existing FaultScope Compose API/PostgreSQL containers remain stopped; the named database volume was not mounted or modified by these tests. No `docker compose down -v` command was run.
- **Not claimed as live-verified:** the external OpenTelemetry Demo's metric names, resource labels, resource limits, and PromQL expressions were not available in this repository. The adapter is implemented and tested, but that environment-specific mapping must be populated and exercised against the Demo version being used.
- `.env` and `.env.example` contents were not inspected.
