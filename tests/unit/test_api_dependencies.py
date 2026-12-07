import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.api import dependencies
from app.api.routes import anomalies as anomaly_routes
from app.api.routes import services as service_routes
from app.api.routes import telemetry as telemetry_routes


class FakeSession:
    def connection(self):
        return object()


@pytest.mark.parametrize("status_code", [400, 404, 409])
def test_route_http_exception_is_not_rewritten(monkeypatch, status_code):
    session = FakeSession()
    closed = False

    def fake_get_db():
        nonlocal closed
        try:
            yield session
        finally:
            closed = True

    monkeypatch.setattr(dependencies, "get_db", fake_get_db)
    dependency = dependencies.get_database_session()
    assert next(dependency) is session

    route_error = HTTPException(status_code=status_code, detail="route error")
    with pytest.raises(HTTPException) as raised:
        dependency.throw(route_error)

    assert raised.value is route_error
    assert closed


def test_lazy_database_connection_failure_is_503(monkeypatch):
    class UnavailableSession:
        def connection(self):
            raise OperationalError("connect", {}, OSError("connection refused"))

    def fake_get_db():
        yield UnavailableSession()

    monkeypatch.setattr(dependencies, "get_db", fake_get_db)
    dependency = dependencies.get_database_session()

    with pytest.raises(HTTPException) as raised:
        next(dependency)

    assert raised.value.status_code == 503
    assert raised.value.detail == "Database service unavailable"


def test_route_query_database_outage_is_503():
    class UnavailableSession:
        def query(self, *args, **kwargs):
            raise OperationalError("SELECT", {}, OSError("connection refused"))

    app = FastAPI()
    app.include_router(service_routes.router, prefix="/api/v1")
    app.dependency_overrides[dependencies.get_database_session] = UnavailableSession

    response = TestClient(app).get("/api/v1/services/")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database service unavailable"}


def test_time_filter_routes_reject_naive_timestamps():
    app = FastAPI()
    app.include_router(telemetry_routes.router, prefix="/api/v1")
    app.include_router(anomaly_routes.router, prefix="/api/v1")
    app.dependency_overrides[dependencies.get_database_session] = FakeSession
    client = TestClient(app)
    service_id = "a9f1f80b-6e15-4e4e-b3cb-3e807eb3f305"

    telemetry_response = client.get(
        f"/api/v1/telemetry/{service_id}",
        params={"start_time": "2025-01-01T12:00:00"},
    )
    anomaly_response = client.get(
        f"/api/v1/anomalies/{service_id}",
        params={"end_time": "2025-01-01T12:00:00"},
    )

    assert telemetry_response.status_code == 422
    assert anomaly_response.status_code == 422


def test_session_acquisition_failure_is_503(monkeypatch):
    def broken_get_db():
        raise RuntimeError("session creation failed")
        yield

    monkeypatch.setattr(dependencies, "get_db", broken_get_db)
    dependency = dependencies.get_database_session()

    with pytest.raises(HTTPException) as raised:
        next(dependency)

    assert raised.value.status_code == 503
