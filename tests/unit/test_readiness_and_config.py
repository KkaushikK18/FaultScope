import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from app import main
from app.core.config import Settings


class FakeConnection:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def execute(self, statement):
        assert str(statement) == "SELECT 1"


class FakeEngine:
    def connect(self):
        return FakeConnection()


class UnavailableEngine:
    def connect(self):
        raise RuntimeError("database is down")


def test_database_password_is_escaped_when_building_connection_url():
    password = "p@ss:/word%"
    settings = Settings(
        DATABASE_URL="postgresql://faultscope@localhost/faultscope_db",
        DATABASE_PASSWORD=password,
    )

    resolved_url = make_url(settings.resolved_database_url)

    assert resolved_url.password == password
    assert resolved_url.host == "localhost"
    assert resolved_url.database == "faultscope_db"


def test_cors_defaults_to_no_origins_and_no_credentials():
    settings = Settings(DATABASE_URL="postgresql://localhost/faultscope")

    assert settings.cors_origin_list == []
    assert settings.CORS_ALLOW_CREDENTIALS is False


def test_cors_origins_are_comma_separated_and_trimmed():
    settings = Settings(
        DATABASE_URL="postgresql://localhost/faultscope",
        CORS_ORIGINS=" https://ui.example, http://localhost:3000 ",
    )

    assert settings.cors_origin_list == [
        "https://ui.example",
        "http://localhost:3000",
    ]


def test_cors_wildcard_is_rejected_when_credentials_are_enabled():
    with pytest.raises(ValidationError, match="wildcard origins"):
        Settings(
            DATABASE_URL="postgresql://localhost/faultscope",
            CORS_ORIGINS="https://ui.example, *",
            CORS_ALLOW_CREDENTIALS=True,
        )


def test_health_is_database_readiness_and_live_is_process_liveness(monkeypatch):
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "engine", FakeEngine())

    with TestClient(main.app) as client:
        ready_response = client.get("/health")
        live_response = client.get("/live")

    assert ready_response.status_code == 200
    assert ready_response.json() == {"status": "ready", "database": "available"}
    assert live_response.status_code == 200
    assert live_response.json() == {"status": "alive"}


def test_health_returns_503_when_database_is_unavailable(monkeypatch):
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "engine", UnavailableEngine())

    with TestClient(main.app) as client:
        response = client.get("/health")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database service unavailable"}
