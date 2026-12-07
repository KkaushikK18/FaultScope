"""Baseline for the PostgreSQL schema created by SQLAlchemy create_all.

Revision ID: 0001_current_schema
Revises:
Create Date: 2026-12-07
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0001_current_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "services",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Unique service identifier",
        ),
        sa.Column("service_name", sa.String(length=255), nullable=False, comment="Service name"),
        sa.Column(
            "environment",
            sa.String(length=50),
            nullable=False,
            comment="Deployment environment (e.g., production, staging, local)",
        ),
        sa.Column("status", sa.String(length=20), nullable=False, comment="Service health status"),
        sa.Column("meta", postgresql.JSONB(astext_type=sa.Text()), nullable=False, comment="Additional service metadata"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="Service registration timestamp",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("service_name", "environment", name="uq_service_name_env"),
    )
    op.create_index("ix_services_service_name", "services", ["service_name"], unique=False)
    op.create_index("ix_services_environment", "services", ["environment"], unique=False)
    op.create_index("ix_services_status", "services", ["status"], unique=False)

    op.create_table(
        "telemetry_records",
        sa.Column(
            "id",
            sa.BigInteger(),
            autoincrement=True,
            nullable=False,
            comment="Telemetry record identifier",
        ),
        sa.Column(
            "service_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Service identifier",
        ),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False, comment="Telemetry timestamp"),
        sa.Column("cpu_usage_percent", sa.Float(), nullable=False, comment="CPU usage percentage [0-100]"),
        sa.Column("memory_usage_percent", sa.Float(), nullable=False, comment="Memory usage percentage [0-100]"),
        sa.Column("request_rate", sa.Float(), nullable=False, comment="Request rate (requests/second)"),
        sa.Column("error_rate_percent", sa.Float(), nullable=False, comment="Error rate percentage [0-100]"),
        sa.Column("p95_latency_ms", sa.Float(), nullable=False, comment="P95 latency in milliseconds"),
        sa.Column("source", sa.String(length=50), nullable=False, comment="Telemetry source (e.g., prometheus, api)"),
        sa.Column("labels", postgresql.JSONB(astext_type=sa.Text()), nullable=False, comment="Additional labels/tags"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, comment="Record creation timestamp"),
        sa.CheckConstraint("cpu_usage_percent >= 0 AND cpu_usage_percent <= 100", name="ck_cpu_range"),
        sa.CheckConstraint("memory_usage_percent >= 0 AND memory_usage_percent <= 100", name="ck_memory_range"),
        sa.CheckConstraint("request_rate >= 0", name="ck_request_rate_positive"),
        sa.CheckConstraint("error_rate_percent >= 0 AND error_rate_percent <= 100", name="ck_error_rate_range"),
        sa.CheckConstraint("p95_latency_ms >= 0", name="ck_latency_positive"),
        sa.ForeignKeyConstraint(["service_id"], ["services.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_telemetry_records_timestamp", "telemetry_records", ["timestamp"], unique=False)
    op.create_index(
        "idx_telemetry_service_timestamp",
        "telemetry_records",
        ["service_id", "timestamp"],
        unique=False,
    )

    op.create_table(
        "anomaly_results",
        sa.Column(
            "id",
            sa.BigInteger(),
            autoincrement=True,
            nullable=False,
            comment="Anomaly result identifier",
        ),
        sa.Column(
            "service_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Service identifier",
        ),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False, comment="Anomaly check timestamp"),
        sa.Column("is_anomaly", sa.Boolean(), nullable=False, comment="Whether an anomaly was detected"),
        sa.Column("anomaly_score", sa.Float(), nullable=True, comment="Anomaly score [0-1], None for rule-based detection"),
        sa.Column("model_name", sa.String(length=100), nullable=False, comment="Detection model name"),
        sa.Column("detection_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False, comment="Additional detection context"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, comment="Record creation timestamp"),
        sa.CheckConstraint(
            "anomaly_score IS NULL OR (anomaly_score >= 0 AND anomaly_score <= 1)",
            name="ck_anomaly_score_range",
        ),
        sa.ForeignKeyConstraint(["service_id"], ["services.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_anomaly_results_timestamp", "anomaly_results", ["timestamp"], unique=False)
    op.create_index("ix_anomaly_results_is_anomaly", "anomaly_results", ["is_anomaly"], unique=False)
    op.create_index(
        "idx_anomaly_service_timestamp",
        "anomaly_results",
        ["service_id", "timestamp"],
        unique=False,
    )
    op.create_index(
        "idx_anomaly_is_anomaly",
        "anomaly_results",
        ["is_anomaly"],
        unique=False,
        postgresql_where=sa.text("is_anomaly = true"),
    )

    op.create_table(
        "incidents",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False, comment="Unique incident identifier"),
        sa.Column("service_id", postgresql.UUID(as_uuid=True), nullable=False, comment="Service identifier"),
        sa.Column("status", sa.String(length=20), nullable=False, comment="Incident status (open, investigating, resolved)"),
        sa.Column("severity", sa.String(length=20), nullable=False, comment="Incident severity (low, medium, high, critical)"),
        sa.Column("anomaly_score", sa.Float(), nullable=True, comment="Anomaly score that triggered the incident"),
        sa.Column("detection_model", sa.String(length=100), nullable=False, comment="Detection model that triggered the incident"),
        sa.Column("meta", postgresql.JSONB(astext_type=sa.Text()), nullable=False, comment="Additional incident context"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, comment="Incident creation timestamp"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, comment="Last update timestamp"),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True, comment="Resolution timestamp (if resolved)"),
        sa.CheckConstraint(
            "anomaly_score IS NULL OR (anomaly_score >= 0 AND anomaly_score <= 1)",
            name="ck_incident_anomaly_score_range",
        ),
        sa.ForeignKeyConstraint(["service_id"], ["services.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_incidents_status", "incidents", ["status"], unique=False)
    op.create_index("ix_incidents_severity", "incidents", ["severity"], unique=False)
    op.create_index("ix_incidents_created_at", "incidents", ["created_at"], unique=False)
    op.create_index(
        "idx_incidents_service_status",
        "incidents",
        ["service_id", "status"],
        unique=False,
    )


def downgrade() -> None:
    raise RuntimeError(
        "The initial schema migration is intentionally irreversible to prevent "
        "accidental deletion of application data."
    )
