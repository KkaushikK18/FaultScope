from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.exceptions import ServiceNotFoundException
from app.core.telemetry_limits import MAX_P95_LATENCY_MS, MAX_REQUEST_RATE
from app.schemas.telemetry import TelemetryRecordCreate
from app.services.anomaly_service import AnomalyService
from app.services.telemetry_service import TelemetryService


METRIC_FIELDS = (
    "cpu_usage_percent",
    "memory_usage_percent",
    "request_rate",
    "error_rate_percent",
    "p95_latency_ms",
)


def valid_telemetry_data():
    return {
        "service_id": uuid4(),
        "timestamp": datetime.now(timezone.utc),
        "cpu_usage_percent": 20.0,
        "memory_usage_percent": 30.0,
        "request_rate": 100.0,
        "error_rate_percent": 1.0,
        "p95_latency_ms": 25.0,
    }


@pytest.mark.parametrize("metric", METRIC_FIELDS)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_telemetry_schema_rejects_non_finite_metrics(metric, value):
    data = valid_telemetry_data()
    data[metric] = value

    with pytest.raises(ValidationError):
        TelemetryRecordCreate.model_validate(data)


def test_telemetry_schema_allows_large_finite_values_within_contract():
    data = valid_telemetry_data()
    data["request_rate"] = MAX_REQUEST_RATE
    data["p95_latency_ms"] = MAX_P95_LATENCY_MS

    telemetry = TelemetryRecordCreate.model_validate(data)

    assert telemetry.request_rate == MAX_REQUEST_RATE
    assert telemetry.p95_latency_ms == MAX_P95_LATENCY_MS


@pytest.mark.parametrize(
    ("metric", "value"),
    [
        ("request_rate", MAX_REQUEST_RATE * 2),
        ("p95_latency_ms", MAX_P95_LATENCY_MS * 2),
    ],
)
def test_telemetry_schema_rejects_extreme_finite_metrics(metric, value):
    data = valid_telemetry_data()
    data[metric] = value

    with pytest.raises(ValidationError):
        TelemetryRecordCreate.model_validate(data)


@pytest.mark.parametrize(
    ("service_type", "method_name"),
    [
        ("telemetry", "get_latest_telemetry"),
        ("telemetry", "count_telemetry"),
        ("anomaly", "count_anomalies"),
    ],
)
def test_service_counts_and_latest_queries_reject_unknown_service(service_type, method_name):
    service_id = uuid4()
    db = Mock()
    service = (
        TelemetryService(db) if service_type == "telemetry" else AnomalyService(db)
    )
    service.service_manager = Mock()
    missing_service = ServiceNotFoundException(str(service_id))
    service.service_manager.get_service_by_id.side_effect = missing_service

    with pytest.raises(ServiceNotFoundException) as raised:
        getattr(service, method_name)(service_id)

    assert raised.value is missing_service
    service.service_manager.get_service_by_id.assert_called_once_with(service_id)
    db.query.assert_not_called()
