"""Run FaultScope's deterministic v0.1 end-to-end acceptance demonstration.

The script creates a uniquely named payment-service, submits an assumed-normal
baseline through the public API, trains and evaluates that service's Isolation
Forest from PostgreSQL, reloads the model, then verifies detection and incident
deduplication through the public API. It leaves demo data in the database so it
can be inspected and must be deleted explicitly when no longer needed.

Run inside the API container (recommended):
    docker compose exec api python scripts/run_phase1_demo.py
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import get_settings
from scripts.train_anomaly_model import train_model


def _api_v1_url(api_url: str) -> str:
    base_url = api_url.rstrip("/")
    return base_url if base_url.endswith("/api/v1") else f"{base_url}/api/v1"


def _request_json(
    api_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout_seconds: float = 10.0,
) -> Any:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(
        f"{api_url.rstrip('/')}/{path.lstrip('/')}",
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            if response.status == 204:
                return None
            return json.load(response)
    except HTTPError as exc:
        details = exc.read(4096).decode("utf-8", errors="replace")
        raise RuntimeError(f"FaultScope returned HTTP {exc.code}: {details}") from exc
    except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"FaultScope API request failed: {exc}") from exc


def _normal_record(service_id: str, timestamp: datetime, index: int) -> dict[str, Any]:
    """Produce a reproducible stationary baseline below the rule thresholds."""
    if index < 0:
        metrics = (46.0, 62.0, 100.0, 1.5, 120.0)
    else:
        rng = random.Random(1729 + index)
        metrics = (
            42.0 + rng.random() * 8.0,
            58.0 + rng.random() * 8.0,
            80.0 + rng.random() * 40.0,
            0.5 + rng.random() * 2.0,
            90.0 + rng.random() * 60.0,
        )
    cpu, memory, request_rate, error_rate, latency = metrics
    return {
        "service_id": service_id,
        "timestamp": timestamp.isoformat(),
        "cpu_usage_percent": round(cpu, 3),
        "memory_usage_percent": round(memory, 3),
        "request_rate": round(request_rate, 3),
        "error_rate_percent": round(error_rate, 3),
        "p95_latency_ms": round(latency, 3),
        "source": "faultscope_phase1_demo",
        "labels": {"phase": "normal_baseline"},
    }


def run_demo(api_url: str, timeout_seconds: float = 10.0) -> dict[str, Any]:
    """Execute the v0.1 scenario and raise if any acceptance assertion fails."""
    api_url = _api_v1_url(api_url)
    service_environment = f"phase1-demo-{uuid4().hex[:8]}"
    service = _request_json(
        api_url,
        "services/",
        method="POST",
        timeout_seconds=timeout_seconds,
        payload={
            "service_name": "payment-service",
            "environment": service_environment,
            "status": "healthy",
            "meta": {"created_by": "run_phase1_demo.py"},
        },
    )
    service_id = service["id"]

    minimum_samples = get_settings().MIN_TRAINING_SAMPLES
    baseline_count = max(minimum_samples + 40, math.ceil(minimum_samples / 0.8) + 1)
    start_time = datetime.now(timezone.utc) - timedelta(seconds=baseline_count - 1)
    for index in range(baseline_count):
        record = _normal_record(
            service_id,
            start_time + timedelta(seconds=index),
            index,
        )
        _request_json(
            api_url,
            "telemetry/",
            method="POST",
            payload=record,
            timeout_seconds=timeout_seconds,
        )

    model_path = train_model(service_id=service_id, days=1)
    query = urlencode({"service_id": service_id})
    reload_result = _request_json(
        api_url,
        f"anomalies/detectors/reload?{query}",
        method="POST",
        timeout_seconds=timeout_seconds,
    )
    if reload_result.get("status") != "success":
        raise RuntimeError(f"Service Isolation Forest failed to reload: {reload_result}")

    detector_info = _request_json(
        api_url,
        f"anomalies/detectors/info?{query}",
        timeout_seconds=timeout_seconds,
    )
    ml_status = detector_info.get("ml_based", {})
    if not ml_status.get("trained") or ml_status.get("service_id") != service_id:
        raise RuntimeError(f"The per-service model is not active: {ml_status}")

    verification_time = datetime.now(timezone.utc)
    normal_after_training = _normal_record(service_id, verification_time, -1)
    normal_after_training["labels"] = {"phase": "post_training_normal_check"}
    normal_response = _request_json(
        api_url,
        "telemetry/",
        method="POST",
        payload=normal_after_training,
        timeout_seconds=timeout_seconds,
    )
    if normal_response.get("id") is None:
        raise RuntimeError("Post-training normal telemetry was not persisted")
    normal_detection = _request_json(
        api_url,
        f"anomalies/{service_id}?anomalies_only=false&limit=1",
        timeout_seconds=timeout_seconds,
    )
    if (
        not normal_detection
        or normal_detection[0].get("model_name") != "isolation_forest"
        or normal_detection[0].get("is_anomaly") is not False
    ):
        raise RuntimeError(
            "The post-training normal sample was not classified as normal by the "
            f"service's Isolation Forest: {normal_detection}"
        )

    abnormal_base = {
        "service_id": service_id,
        "cpu_usage_percent": 99.0,
        "memory_usage_percent": 98.0,
        "request_rate": 1_000.0,
        "error_rate_percent": 50.0,
        "p95_latency_ms": 5_000.0,
        "source": "faultscope_phase1_demo",
        "labels": {"phase": "controlled_synthetic_fault"},
    }
    for offset in (1, 2):
        _request_json(
            api_url,
            "telemetry/",
            method="POST",
            payload={
                **abnormal_base,
                "timestamp": (verification_time + timedelta(seconds=offset)).isoformat(),
            },
            timeout_seconds=timeout_seconds,
        )

    anomalies = _request_json(
        api_url,
        f"anomalies/{service_id}?anomalies_only=true&limit=10",
        timeout_seconds=timeout_seconds,
    )
    if len(anomalies) < 2 or not all(
        item["is_anomaly"] and item["model_name"] == "isolation_forest"
        for item in anomalies[:2]
    ):
        raise RuntimeError(
            "The two controlled abnormal samples were not both detected by the "
            f"service's Isolation Forest: {anomalies}"
        )

    incidents = _request_json(
        api_url,
        f"incidents/?service_id={service_id}&status=open&limit=10",
        timeout_seconds=timeout_seconds,
    )
    if len(incidents) != 1 or incidents[0].get("meta", {}).get("anomaly_count") != 2:
        raise RuntimeError(
            "Expected one OPEN incident containing both anomaly observations; "
            f"received {incidents}"
        )
    incident = incidents[0]
    retrieved_incident = _request_json(
        api_url,
        f"incidents/{incident['id']}",
        timeout_seconds=timeout_seconds,
    )
    if retrieved_incident.get("service_id") != service_id:
        raise RuntimeError("Retrieved incident is not associated with the demo service")

    return {
        "service_id": service_id,
        "service_name": service["service_name"],
        "environment": service["environment"],
        "baseline_samples": baseline_count,
        "model_path": model_path,
        "detector": ml_status["name"],
        "normal_post_training_telemetry_id": normal_response["id"],
        "detected_anomalies": [item["id"] for item in anomalies[:2]],
        "incident_id": incident["id"],
        "incident_status": incident["status"],
        "incident_severity": incident["severity"],
        "incident_anomaly_count": incident["meta"]["anomaly_count"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the complete simulated-telemetry FaultScope v0.1 demo"
    )
    parser.add_argument(
        "--api-url",
        default="http://localhost:8000",
        help="FaultScope API base URL (default: http://localhost:8000)",
    )
    parser.add_argument("--timeout-seconds", type=float, default=10.0)
    args = parser.parse_args()
    if args.timeout_seconds <= 0:
        parser.error("--timeout-seconds must be greater than zero")

    result = run_demo(args.api_url, timeout_seconds=args.timeout_seconds)
    print(json.dumps(result, indent=2))
    print(
        "\nPhase 1 acceptance flow passed. The service, telemetry, model artifact, "
        "anomalies, and incident remain available for inspection."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
