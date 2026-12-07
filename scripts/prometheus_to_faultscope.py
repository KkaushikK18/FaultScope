"""Poll Prometheus using explicit PromQL and POST normalized samples to FaultScope.

Prometheus metric names and resource labels vary between OpenTelemetry Demo
versions and deployments. This adapter therefore requires operator-verified
PromQL for every normalized field instead of guessing an unsafe metric mapping.

Example:
    python scripts/prometheus_to_faultscope.py \
        --prometheus-url http://localhost:9090 \
        --faultscope-url http://localhost:8000/api/v1 \
        --service-id <FAULTSCOPE_SERVICE_UUID> \
        --service-name checkout \
        --query-config scripts/prometheus_queries.json
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen
from uuid import UUID

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.schemas.telemetry import TelemetryRecordCreate

logger = logging.getLogger("faultscope.prometheus_adapter")
METRIC_FIELDS = (
    "cpu_usage_percent",
    "memory_usage_percent",
    "request_rate",
    "error_rate_percent",
    "p95_latency_ms",
)
SERVICE_NAME_TOKEN = "{service_name}"


def load_query_config(path: str | Path) -> dict[str, str]:
    """Load and validate the five required PromQL templates from JSON."""
    try:
        with Path(path).open("r", encoding="utf-8") as file:
            config = json.load(file)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Unable to read Prometheus query config: {exc}") from exc

    if not isinstance(config, dict) or not isinstance(config.get("queries"), dict):
        raise ValueError("Query config must contain a 'queries' JSON object")
    queries = config["queries"]
    missing = sorted(set(METRIC_FIELDS) - set(queries))
    unexpected = sorted(set(queries) - set(METRIC_FIELDS))
    if missing or unexpected:
        raise ValueError(
            f"Query config fields do not match the normalized contract; "
            f"missing={missing}, unexpected={unexpected}"
        )

    for field in METRIC_FIELDS:
        query = queries[field]
        if not isinstance(query, str) or not query.strip():
            raise ValueError(f"PromQL for {field} must be a non-empty string")
        if query.strip().startswith("REPLACE_WITH_"):
            raise ValueError(f"PromQL for {field} has not been configured")
        service_filter = re.search(
            r'\{[^{}]*[A-Za-z_][A-Za-z0-9_.-]*\s*=\s*"\{service_name\}"[^{}]*\}',
            query,
        )
        if service_filter is None:
            raise ValueError(
                f"PromQL for {field} must use {SERVICE_NAME_TOKEN} as an equality "
                "label value inside a selector so queries cannot silently mix services"
            )
    return {field: queries[field] for field in METRIC_FIELDS}


def render_query(template: str, service_name: str) -> str:
    """Substitute the service name as a PromQL string literal."""
    if not service_name.strip():
        raise ValueError("service_name must not be empty")
    # Query templates include the quotes around the token; insert only the
    # JSON-escaped string contents to avoid producing doubled quote delimiters.
    escaped_service_name = json.dumps(service_name, ensure_ascii=True)[1:-1]
    return template.replace(SERVICE_NAME_TOKEN, escaped_service_name)


def query_prometheus_value(
    prometheus_url: str,
    query: str,
    *,
    evaluation_time: float,
    timeout_seconds: float = 10.0,
) -> float:
    """Evaluate one instant query and require exactly one finite result series."""
    endpoint = urljoin(prometheus_url.rstrip("/") + "/", "api/v1/query")
    request_url = f"{endpoint}?{urlencode({'query': query, 'time': evaluation_time})}"
    request = Request(request_url, headers={"Accept": "application/json"})

    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            payload = json.load(response)
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Prometheus query request failed: {exc}") from exc

    if not isinstance(payload, dict) or payload.get("status") != "success":
        message = payload.get("error", "invalid Prometheus response") if isinstance(payload, dict) else "invalid Prometheus response"
        raise RuntimeError(f"Prometheus query failed: {message}")

    data = payload.get("data")
    if not isinstance(data, dict) or data.get("resultType") != "vector":
        raise RuntimeError("Prometheus query must return an instant vector")
    results = data.get("result")
    if not isinstance(results, list) or len(results) != 1:
        count = len(results) if isinstance(results, list) else "invalid"
        raise RuntimeError(
            f"PromQL must aggregate to exactly one series for the configured service; got {count}"
        )

    sample = results[0].get("value") if isinstance(results[0], dict) else None
    if not isinstance(sample, list) or len(sample) != 2:
        raise RuntimeError("Prometheus returned a malformed instant-vector sample")
    try:
        value = float(sample[1])
    except (TypeError, ValueError, OverflowError) as exc:
        raise RuntimeError("Prometheus returned a non-numeric sample") from exc
    if not math.isfinite(value):
        raise RuntimeError("Prometheus returned a non-finite sample")
    return value


def collect_normalized_record(
    *,
    prometheus_url: str,
    service_id: UUID,
    service_name: str,
    queries: dict[str, str],
    timeout_seconds: float = 10.0,
    evaluation_time: float | None = None,
) -> dict[str, Any]:
    """Query all fields at one evaluation instant and validate the normalized record."""
    timestamp = time.time() if evaluation_time is None else evaluation_time
    metrics = {
        field: query_prometheus_value(
            prometheus_url,
            render_query(queries[field], service_name),
            evaluation_time=timestamp,
            timeout_seconds=timeout_seconds,
        )
        for field in METRIC_FIELDS
    }
    record = TelemetryRecordCreate(
        service_id=service_id,
        timestamp=datetime.fromtimestamp(timestamp, tz=timezone.utc),
        source="prometheus",
        labels={"prometheus_service_name": service_name},
        **metrics,
    )
    return record.model_dump(mode="json")


def post_telemetry(
    faultscope_url: str,
    record: dict[str, Any],
    *,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """POST one normalized record to FaultScope and return its API response."""
    endpoint = urljoin(faultscope_url.rstrip("/") + "/", "telemetry/")
    request = Request(
        endpoint,
        data=json.dumps(record).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            result = json.load(response)
    except HTTPError as exc:
        details = exc.read(4096).decode("utf-8", errors="replace")
        raise RuntimeError(
            f"FaultScope rejected telemetry with HTTP {exc.code}: {details}"
        ) from exc
    except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"FaultScope telemetry request failed: {exc}") from exc

    if not isinstance(result, dict) or "id" not in result:
        raise RuntimeError("FaultScope returned an invalid telemetry response")
    return result


def collect_and_send(
    *,
    prometheus_url: str,
    faultscope_url: str,
    service_id: UUID,
    service_name: str,
    queries: dict[str, str],
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Collect one complete Prometheus snapshot and ingest it atomically at the API."""
    record = collect_normalized_record(
        prometheus_url=prometheus_url,
        service_id=service_id,
        service_name=service_name,
        queries=queries,
        timeout_seconds=timeout_seconds,
    )
    return post_telemetry(
        faultscope_url,
        record,
        timeout_seconds=timeout_seconds,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Poll Prometheus and send normalized telemetry to FaultScope"
    )
    parser.add_argument("--prometheus-url", required=True, help="Prometheus base URL")
    parser.add_argument(
        "--faultscope-url",
        default="http://localhost:8000/api/v1",
        help="FaultScope API v1 base URL",
    )
    parser.add_argument("--service-id", required=True, type=UUID)
    parser.add_argument(
        "--service-name",
        required=True,
        help="Exact Prometheus service label value represented by this FaultScope service",
    )
    parser.add_argument("--query-config", required=True, type=Path)
    parser.add_argument(
        "--interval-seconds", type=float, default=60.0,
        help="Polling interval for continuous mode (default: 60)",
    )
    parser.add_argument("--timeout-seconds", type=float, default=10.0)
    parser.add_argument("--once", action="store_true", help="Collect one snapshot and exit")
    args = parser.parse_args()

    if args.interval_seconds <= 0 or args.timeout_seconds <= 0:
        parser.error("interval and timeout must be greater than zero")
    try:
        queries = load_query_config(args.query_config)
    except ValueError as exc:
        parser.error(str(exc))

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    while True:
        try:
            result = collect_and_send(
                prometheus_url=args.prometheus_url,
                faultscope_url=args.faultscope_url,
                service_id=args.service_id,
                service_name=args.service_name,
                queries=queries,
                timeout_seconds=args.timeout_seconds,
            )
            logger.info(
                "Ingested Prometheus sample id=%s service_id=%s timestamp=%s",
                result["id"],
                result.get("service_id"),
                result.get("timestamp"),
            )
        except Exception:
            logger.exception("Prometheus collection cycle failed; no partial snapshot was sent")
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(args.interval_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
