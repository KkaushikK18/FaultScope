"""PostgreSQL-backed tests for automatic incident creation and its API."""

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import sessionmaker

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
if not TEST_DATABASE_URL:
    pytest.skip(
        "Set TEST_DATABASE_URL to an isolated PostgreSQL database to run integration tests",
        allow_module_level=True,
    )

os.environ.setdefault("DATABASE_URL", TEST_DATABASE_URL)

from app.api.dependencies import get_database_session
from app.api.routes import incidents, telemetry
from app.database.base import Base
from app.database.models import Incident, Service, TelemetryRecord
from app.services.anomaly_service import AnomalyService


@pytest.fixture(scope="module")
def database_engine():
    engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture

def db_session(database_engine):
    factory = sessionmaker(bind=database_engine)
    db = factory()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture

def api_client(database_engine):
    factory = sessionmaker(bind=database_engine)
    app = FastAPI()
    app.include_router(telemetry.router, prefix="/api/v1")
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


def test_anomalous_telemetry_creates_deduplicated_incident_and_api_lifecycle(
    db_session,
    api_client,
    monkeypatch,
):
    monkeypatch.setattr(
        AnomalyService, "_load_ml_model", lambda self, service_id: None
    )

    service = Service(
        service_name=f"incident-test-{uuid4()}",
        environment="test",
        status="healthy",
        meta={},
    )
    db_session.add(service)
    db_session.commit()
    db_session.refresh(service)

    try:
        first_timestamp = datetime.now(timezone.utc)

        def post_anomaly(offset: int):
            return api_client.post(
                "/api/v1/telemetry/",
                json={
                    "service_id": str(service.id),
                    "timestamp": (first_timestamp + timedelta(seconds=offset)).isoformat(),
                    "cpu_usage_percent": 95.0,
                    "memory_usage_percent": 60.0,
                    "request_rate": 100.0,
                    "error_rate_percent": 1.0,
                    "p95_latency_ms": 100.0,
                    "source": "test",
                    "labels": {},
                },
            )

        for offset in range(3):
            response = post_anomaly(offset)
            assert response.status_code == 201

        incidents_for_service = (
            db_session.query(Incident)
            .filter(Incident.service_id == service.id)
            .all()
        )
        assert len(incidents_for_service) == 1
        incident = incidents_for_service[0]
        incident_id = incident.id
        assert incident.meta["anomaly_count"] == 3

        response = api_client.get(
            "/api/v1/incidents/",
            params={"service_id": str(service.id), "status": "open"},
        )
        assert response.status_code == 200
        assert len(response.json()) == 1
        assert response.json()[0]["id"] == str(incident_id)

        response = api_client.patch(
            f"/api/v1/incidents/{incident_id}",
            json={"status": "investigating"},
        )
        assert response.status_code == 200
        assert response.json()["status"] == "investigating"

        response = api_client.patch(
            f"/api/v1/incidents/{incident_id}",
            json={"status": "resolved"},
        )
        assert response.status_code == 200
        assert response.json()["resolved_at"] is not None

        response = post_anomaly(3)
        assert response.status_code == 201
        db_session.expire_all()
        current_incidents = (
            db_session.query(Incident)
            .filter(Incident.service_id == service.id)
            .all()
        )
        assert len(current_incidents) == 2
        assert sum(item.status == "open" for item in current_incidents) == 1
        assert sum(item.status == "resolved" for item in current_incidents) == 1

        response = api_client.get(f"/api/v1/incidents/{uuid4()}")
        assert response.status_code == 404
    finally:
        db_session.execute(delete(Service).where(Service.id == service.id))
        db_session.commit()


def test_detection_failure_rolls_back_telemetry(db_session, api_client, monkeypatch):
    def fail_detection(self, telemetry_record, use_ml=True):
        raise RuntimeError("detector failed")

    monkeypatch.setattr(
        AnomalyService, "_load_ml_model", lambda self, service_id: None
    )
    monkeypatch.setattr(AnomalyService, "detect_from_telemetry", fail_detection)

    service = Service(
        service_name=f"incident-rollback-test-{uuid4()}",
        environment="test",
        status="healthy",
        meta={},
    )
    db_session.add(service)
    db_session.commit()
    db_session.refresh(service)

    try:
        response = api_client.post(
            "/api/v1/telemetry/",
            json={
                "service_id": str(service.id),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "cpu_usage_percent": 95.0,
                "memory_usage_percent": 60.0,
                "request_rate": 100.0,
                "error_rate_percent": 1.0,
                "p95_latency_ms": 100.0,
                "source": "test",
                "labels": {},
            },
        )
        assert response.status_code == 500
        assert "was not stored" in response.json()["detail"]

        assert (
            db_session.query(TelemetryRecord)
            .filter(TelemetryRecord.service_id == service.id)
            .count()
            == 0
        )
    finally:
        db_session.execute(delete(Service).where(Service.id == service.id))
        db_session.commit()
