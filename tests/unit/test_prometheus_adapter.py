"""Tests for strict Prometheus-to-normalized-telemetry adaptation."""

import io
import json
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest

from scripts import prometheus_to_faultscope as adapter


VALID_QUERIES = {
    field: f"sum(metric{{service_name=\"{{service_name}}\"}})"
    for field in adapter.METRIC_FIELDS
}


def test_query_config_requires_each_contract_field_and_service_filter(tmp_path):
    config_path = tmp_path / "queries.json"
    config_path.write_text(
        json.dumps({"queries": VALID_QUERIES}),
        encoding="utf-8",
    )

    assert adapter.load_query_config(config_path) == VALID_QUERIES

    invalid = dict(VALID_QUERIES)
    invalid.pop("p95_latency_ms")
    config_path.write_text(json.dumps({"queries": invalid}), encoding="utf-8")
    with pytest.raises(ValueError, match="missing=.*p95_latency_ms"):
        adapter.load_query_config(config_path)

    invalid = dict(VALID_QUERIES)
    invalid["cpu_usage_percent"] = "sum(metric)"
    config_path.write_text(json.dumps({"queries": invalid}), encoding="utf-8")
    with pytest.raises(ValueError, match="equality label value inside a selector"):
        adapter.load_query_config(config_path)

    invalid["cpu_usage_percent"] = "vector({service_name})"
    config_path.write_text(json.dumps({"queries": invalid}), encoding="utf-8")
    with pytest.raises(ValueError, match="equality label value inside a selector"):
        adapter.load_query_config(config_path)


def test_query_config_rejects_unconfigured_example_templates(tmp_path):
    queries = dict(VALID_QUERIES)
    queries["cpu_usage_percent"] = "REPLACE_WITH_PROMQL{service_name=\"{service_name}\"}"
    path = tmp_path / "queries.json"
    path.write_text(json.dumps({"queries": queries}), encoding="utf-8")

    with pytest.raises(ValueError, match="has not been configured"):
        adapter.load_query_config(path)


def test_service_name_is_escaped_as_promql_string_literal():
    rendered = adapter.render_query(
        'metric{service_name="{service_name}"}',
        'checkout"service',
    )

    assert rendered == 'metric{service_name="checkout\\"service"}'


def test_prometheus_query_requires_one_finite_vector_and_pins_evaluation_time(
    monkeypatch,
):
    captured = {}
    response_body = {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [{"metric": {"service_name": "checkout"}, "value": [123.0, "42.5"]}],
        },
    }

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        return io.BytesIO(json.dumps(response_body).encode("utf-8"))

    monkeypatch.setattr(adapter, "urlopen", fake_urlopen)
    value = adapter.query_prometheus_value(
        "http://prometheus:9090",
        'sum(metric{service_name="checkout"})',
        evaluation_time=123.0,
        timeout_seconds=4.0,
    )

    parsed = parse_qs(urlparse(captured["url"]).query)
    assert parsed["time"] == ["123.0"]
    assert parsed["query"] == ['sum(metric{service_name="checkout"})']
    assert captured["timeout"] == 4.0
    assert value == 42.5


def test_prometheus_query_rejects_multiple_series(monkeypatch):
    payload = {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [
                {"value": [123.0, "1"]},
                {"value": [123.0, "2"]},
            ],
        },
    }
    monkeypatch.setattr(
        adapter,
        "urlopen",
        lambda request, timeout: io.BytesIO(json.dumps(payload).encode("utf-8")),
    )

    with pytest.raises(RuntimeError, match="exactly one series"):
        adapter.query_prometheus_value(
            "http://prometheus:9090",
            "sum(metric)",
            evaluation_time=123.0,
        )


def test_collect_normalized_record_uses_one_time_and_api_validation(monkeypatch):
    service_id = uuid4()
    query_times = []
    values = {
        "cpu_usage_percent": 45.0,
        "memory_usage_percent": 60.0,
        "request_rate": 12.0,
        "error_rate_percent": 1.0,
        "p95_latency_ms": 90.0,
    }

    def fake_query(url, query, *, evaluation_time, timeout_seconds):
        query_times.append(evaluation_time)
        assert 'service_name="checkout"' in query
        return values[next(field for field in adapter.METRIC_FIELDS if field in query)]

    queries = {
        field: f"{field}{{service_name=\"{{service_name}}\"}}"
        for field in adapter.METRIC_FIELDS
    }
    monkeypatch.setattr(adapter, "query_prometheus_value", fake_query)

    record = adapter.collect_normalized_record(
        prometheus_url="http://prometheus:9090",
        service_id=service_id,
        service_name="checkout",
        queries=queries,
        evaluation_time=1_800_000_000.0,
    )

    assert set(query_times) == {1_800_000_000.0}
    assert record["service_id"] == str(service_id)
    actual_timestamp = datetime.fromisoformat(
        record["timestamp"].replace("Z", "+00:00")
    )
    assert actual_timestamp == datetime.fromtimestamp(
        1_800_000_000.0, tz=timezone.utc
    )
    assert record["source"] == "prometheus"
    assert record["labels"] == {"prometheus_service_name": "checkout"}
    assert record["request_rate"] == 12.0


def test_collect_normalized_record_rejects_invalid_percentages(monkeypatch):
    queries = {
        field: f"{field}{{service_name=\"{{service_name}}\"}}"
        for field in adapter.METRIC_FIELDS
    }
    monkeypatch.setattr(
        adapter,
        "query_prometheus_value",
        lambda *args, **kwargs: 101.0
        if "cpu_usage_percent" in args[1]
        else 1.0,
    )

    with pytest.raises(ValueError):
        adapter.collect_normalized_record(
            prometheus_url="http://prometheus:9090",
            service_id=uuid4(),
            service_name="checkout",
            queries=queries,
            evaluation_time=1_800_000_000.0,
        )
