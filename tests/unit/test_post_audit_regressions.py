"""Regression coverage for the post-fix audit findings."""

import sys
from types import SimpleNamespace
from uuid import uuid4

from app.core.config import Settings
from app.database import connection as database_connection
from scripts import verify_setup


def test_setup_verification_does_not_print_database_credentials(monkeypatch, capsys):
    settings = Settings(
        DATABASE_URL="postgresql://faultscope:do-not-print-this@localhost/faultscope"
    )
    monkeypatch.setattr("app.core.config.get_settings", lambda: settings)

    assert verify_setup.verify_config()
    output = capsys.readouterr().out

    assert "do-not-print-this" not in output
    assert "postgresql" in output
    assert "Database URL" not in output


def test_training_cli_accepts_maximum_supported_contamination(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/faultscope_test")
    from scripts import train_anomaly_model

    calls = {}
    monkeypatch.setattr(
        train_anomaly_model, "train_model", lambda **kwargs: calls.update(kwargs)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "train_anomaly_model.py",
            "--service-id",
            str(uuid4()),
            "--contamination",
            "0.5",
        ],
    )

    train_anomaly_model.main()

    assert calls["contamination"] == 0.5


def test_startup_migration_lock_precedes_alembic_upgrade(monkeypatch):
    class FakeConnection:
        def __init__(self):
            self.statements = []

        def execute(self, statement):
            self.statements.append(str(statement))

    class FakeTransaction:
        def __init__(self, connection):
            self.connection = connection

        def __enter__(self):
            return self.connection

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    connection = FakeConnection()

    class FakeEngine:
        def begin(self):
            return FakeTransaction(connection)

    class FakeMigrationContext:
        def get_current_heads(self):
            return ["0001_current_schema"]

    upgrade_observed = {}

    def fake_upgrade(config, revision):
        upgrade_observed["revision"] = revision
        upgrade_observed["connection"] = config.attributes["connection"]
        upgrade_observed["statements"] = list(connection.statements)

    monkeypatch.setattr(database_connection, "engine", FakeEngine())
    monkeypatch.setattr(
        database_connection,
        "MigrationContext",
        SimpleNamespace(configure=lambda current_connection: FakeMigrationContext()),
    )
    monkeypatch.setattr(database_connection.command, "upgrade", fake_upgrade)

    database_connection.init_db()

    assert upgrade_observed["revision"] == "head"
    assert upgrade_observed["connection"] is connection
    assert upgrade_observed["statements"] == [
        "SELECT pg_advisory_xact_lock(734820296101)"
    ]
