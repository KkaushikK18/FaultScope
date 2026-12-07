import numpy as np
import pytest

from app.core.telemetry_limits import MAX_REQUEST_RATE
from app.database.models.telemetry import TelemetryRecord
from app.ml.features.feature_extractor import FeatureExtractor


BASE_METRICS = {
    "cpu_usage_percent": 20.0,
    "memory_usage_percent": 30.0,
    "request_rate": 100.0,
    "error_rate_percent": 1.0,
    "p95_latency_ms": 25.0,
}
EXTRACTION_METHODS = ("telemetry", "dict", "batch")


def make_telemetry(**overrides):
    metrics = {**BASE_METRICS, **overrides}
    return TelemetryRecord(**metrics)


def extract(method, metrics):
    record = make_telemetry(**metrics)
    if method == "telemetry":
        return FeatureExtractor.extract_from_telemetry(record)
    if method == "dict":
        return FeatureExtractor.extract_from_dict(dict(vars(record)))
    return FeatureExtractor.extract_batch([record])[0]


@pytest.mark.parametrize("method", EXTRACTION_METHODS)
def test_feature_extraction_uses_float64_for_large_supported_values(method):
    features = extract(method, {"request_rate": MAX_REQUEST_RATE})

    assert features.dtype == np.float64
    assert np.isfinite(features).all()
    assert features[2] == MAX_REQUEST_RATE


@pytest.mark.parametrize("method", EXTRACTION_METHODS)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_feature_extraction_rejects_non_finite_metrics(method, value):
    with pytest.raises(ValueError, match="finite numeric values"):
        extract(method, {"request_rate": value})


@pytest.mark.parametrize("method", EXTRACTION_METHODS)
def test_feature_extraction_rejects_values_outside_supported_metric_range(method):
    with pytest.raises(ValueError, match="supported metric ranges"):
        extract(method, {"request_rate": MAX_REQUEST_RATE * 2})


@pytest.mark.parametrize("method", EXTRACTION_METHODS)
def test_feature_extraction_rejects_values_not_representable_as_float64(method):
    with pytest.raises(ValueError, match="finite numeric values"):
        extract(method, {"request_rate": 10 ** 400})


def test_empty_batch_has_float64_dtype():
    features = FeatureExtractor.extract_batch([])

    assert features.shape == (0, 5)
    assert features.dtype == np.float64
