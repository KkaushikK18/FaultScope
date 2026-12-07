"""Full PostgreSQL-backed v0.1 training-to-incident acceptance scenario.

Run with TEST_DATABASE_URL pointing at a disposable PostgreSQL database.
"""

import json
import math
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
if not TEST_DATABASE_URL:
    pytest.skip(
        "Set TEST_DATABASE_URL to an isolated PostgreSQL database to run v0.1 acceptance",
        allow_module_level=True,
    )

os.environ.setdefault("DATABASE_URL", TEST_DATABASE_URL)

from app.api.dependencies import get_database_session
from app.api.routes import anomalies, incidents, services, telemetry
from app.database.base import Base
from app.ml.model_loader import ModelLoader
from app.services import anomaly_service as anomaly_service_module
from scripts import train_anomaly_model


@pytest.fixture(scope="module")
def database_engine():
    engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture

def api_client(database_engine):
    factory = sessionmaker(bind=database_engine)
    app = FastAPI()
    app.include_router(services.router, prefix="/api/v1")
    app.include_router(telemetry.router, prefix="/api/v1")
    app.include_router(anomalies.router, prefix="/api/v1")
    app.include_router(incidents.router, prefix="/api/v1")

    def override_database_session():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_database_session] = override_database_session
    with TestClient(app) as client:
        yield client


def _telemetry_payload(service_id: str, timestamp: datetime, index: int) -> dict:
    return {
        "service_id": service_id,
        "timestamp": timestamp.isoformat(),
        "cpu_usage_percent": round(45 + 8 * math.sin(index / 8), 4),
        "memory_usage_percent": round(62 + 6 * math.cos(index / 12), 4),
        "request_rate": round(100 + 20 * math.sin(index / 6), 4),
        "error_rate_percent": round(1.5 + 0.5 * math.cos(index / 9), 4),
        "p95_latency_ms": round(120 + 20 * math.sin(index / 7), 4),
        "source": "v01-acceptance-test",
        "labels": {"phase": "normal"},
    }


def test_v01_trains_service_model_detects_fault_and_deduplicates_incident(
    api_client,
    database_engine,
    tmp_path,
    monkeypatch,
):
    model_loader = ModelLoader(str(tmp_path / "models"))
    monkeypatch.setattr(
        train_anomaly_model,
        "SessionLocal",
        lambda: sessionmaker(bind=database_engine)(),
    )
    monkeypatch.setattr(train_anomaly_model, "ModelLoader", lambda: model_loader)
    monkeypatch.setattr(anomaly_service_module, "ModelLoader", lambda: model_loader)

    service_response = api_client.post(
        "/api/v1/services/",
        json={
            "service_name": f"payment-service-{uuid4().hex[:8]}",
            "environment": "acceptance-test",
            "status": "healthy",
            "meta": {"test": "v0.1 end-to-end"},
        },
    )
    assert service_response.status_code == 201, service_response.text
    service_id = service_response.json()["id"]

    baseline_count = 150
    first_timestamp = datetime.now(timezone.utc) - timedelta(seconds=baseline_count)
    for index in range(baseline_count):
        response = api_client.post(
            "/api/v1/telemetry/",
            json=_telemetry_payload(
                service_id,
                first_timestamp + timedelta(seconds=index),
                index,
            ),
        )
        assert response.status_code == 201, response.text

    train_model_path = train_anomaly_model.train_model(service_id, days=1)
    model_path = model_loader.get_model_path_for_service(service_id)
    assert model_path is not None
    assert str(model_path) == train_model_path
    artifact_metadata = json.loads(
        (model_path / "metadata.json").read_text(encoding="utf-8")
    )["training_metadata"]
    assert artifact_metadata["n_training_samples"] >= 100
    assert artifact_metadata["n_validation_samples"] > 0
    assert artifact_metadata["evaluation"]["synthetic_stress_probe_detection_rate"] >= 0.9

    query = {"service_id": service_id}
    reload_response = api_client.post(
        "/api/v1/anomalies/detectors/reload", params=query
    )
    assert reload_response.status_code == 200, reload_response.text
    assert reload_response.json()["status"] == "success"

    status_response = api_client.get(
        "/api/v1/anomalies/detectors/info", params=query
    )
    assert status_response.status_code == 200
    ml_status = status_response.json()["ml_based"]
    assert ml_status["trained"] is True
    assert ml_status["service_id"] == service_id

    normal_timestamp = datetime.now(timezone.utc)
    normal_response = api_client.post(
        "/api/v1/telemetry/",
        json=_telemetry_payload(service_id, normal_timestamp, 80),
    )
    assert normal_response.status_code == 201, normal_response.text
    normal_anomaly = api_client.get(
        f"/api/v1/anomalies/{service_id}",
        params={"anomalies_only": False, "limit": 1},
    )
    assert normal_anomaly.status_code == 200
    assert normal_anomaly.json()[0]["model_name"] == "isolation_forest"
    assert normal_anomaly.json()[0]["is_anomaly"] is False

    fault_timestamp = datetime.now(timezone.utc)
    fault_payload = {
        "service_id": service_id,
        "cpu_usage_percent": 99.0,
        "memory_usage_percent": 98.0,
        "request_rate": 1_000.0,
        "error_rate_percent": 50.0,
        "p95_latency_ms": 5_000.0,
        "source": "v01-acceptance-test",
        "labels": {"phase": "controlled-fault"},
    }
    for offset in (1, 2):
        response = api_client.post(
            "/api/v1/telemetry/",
            json={
                **fault_payload,
                "timestamp": (fault_timestamp + timedelta(seconds=offset)).isoformat(),
            },
        )
        assert response.status_code == 201, response.text

    anomaly_response = api_client.get(
        f"/api/v1/anomalies/{service_id}",
        params={"anomalies_only": True, "limit": 10},
    )
    assert anomaly_response.status_code == 200
    anomalies_found = anomaly_response.json()
    assert len(anomalies_found) == 2
    assert all(item["model_name"] == "isolation_forest" for item in anomalies_found)
    assert all(item["is_anomaly"] is True for item in anomalies_found)
    assert all(item["anomaly_score"] is not None for item in anomalies_found)

    incidents_response = api_client.get(
        "/api/v1/incidents/",
        params={"service_id": service_id, "status": "open", "limit": 10},
    )
    assert incidents_response.status_code == 200
    open_incidents = incidents_response.json()
    assert len(open_incidents) == 1
    incident = open_incidents[0]
    assert incident["service_id"] == service_id
    assert incident["detection_model"] == "isolation_forest"
    assert incident["severity"] in {"low", "medium", "high", "critical"}
    assert incident["meta"]["anomaly_count"] == 2

    retrieved_incident = api_client.get(f"/api/v1/incidents/{incident['id']}")
    assert retrieved_incident.status_code == 200
    assert retrieved_incident.json()["id"] == incident["id"]

    # Repeated abnormal samples enrich the same active incident rather than opening duplicates.
    assert len(open_incidents) == 1
    delete_response = api_client.delete(f"/api/v1/services/{service_id}")
    assert delete_response.status_code == 204
