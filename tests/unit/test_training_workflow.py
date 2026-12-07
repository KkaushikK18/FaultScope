"""Unit tests for temporal model validation and synthetic stress probes."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from app.core.exceptions import InsufficientTrainingDataException
from app.ml.detectors.isolation_forest import IsolationForestDetector
from scripts.train_anomaly_model import (
    _make_controlled_stress_probe,
    _split_temporal_records,
    evaluate_detector,
)


def _record(timestamp: datetime, record_id: int):
    return SimpleNamespace(timestamp=timestamp, id=record_id)


def test_temporal_split_keeps_newest_twenty_percent_out_of_training():
    origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
    records = [_record(origin + timedelta(minutes=index), index) for index in range(10)]

    training, validation = _split_temporal_records(list(reversed(records)))

    assert [record.id for record in training] == list(range(8))
    assert [record.id for record in validation] == [8, 9]


def test_temporal_split_rejects_dataset_without_holdout():
    origin = datetime(2026, 1, 1, tzinfo=timezone.utc)

    with pytest.raises(
        InsufficientTrainingDataException, match="Insufficient training data"
    ):
        _split_temporal_records([_record(origin, 1)])


def test_anomaly_score_mapping_is_monotonic_without_training_range_clipping():
    detector = IsolationForestDetector()

    normal = detector._normalize_score(0.1)
    decision_boundary = detector._normalize_score(0.0)
    anomaly = detector._normalize_score(-0.1)
    beyond_training_range = detector._normalize_score(-0.5)

    assert normal == pytest.approx(1.0 - anomaly)
    assert decision_boundary == pytest.approx(0.5)
    assert anomaly > decision_boundary > normal
    assert anomaly < 1.0
    assert beyond_training_range > anomaly
    assert beyond_training_range < 1.0


def test_isolation_forest_rejects_invalid_training_and_inference_shapes():
    detector = IsolationForestDetector(n_estimators=10)

    with pytest.raises(ValueError, match="at least two samples"):
        detector.train(np.ones((1, 5)))
    with pytest.raises(ValueError, match=r"shape \(n_samples, 5\)"):
        detector.train(np.ones((10, 4)))


def test_controlled_stress_probe_stays_within_contract_ranges():
    baseline = np.array([[45.0, 60.0, 100.0, 1.0, 120.0]])

    stressed = _make_controlled_stress_probe(baseline)

    assert stressed.shape == (1, 5)
    assert stressed[0].tolist() == [95.0, 90.0, 1_000.0, 25.0, 3_000.0]
    assert np.isfinite(stressed).all()


def test_training_evaluation_reports_unlabeled_holdout_as_assumed_normal():
    rng = np.random.default_rng(17)
    baseline = np.column_stack(
        [
            rng.normal(45, 2, 160),
            rng.normal(60, 2, 160),
            rng.normal(100, 5, 160),
            rng.normal(1, 0.2, 160),
            rng.normal(120, 5, 160),
        ]
    )
    detector = IsolationForestDetector(contamination=0.05, n_estimators=40)
    detector.train(baseline[:120])

    evaluation = evaluate_detector(detector, baseline[120:])

    assert evaluation["held_out_samples"] == 40
    assert evaluation["synthetic_stress_probe_samples"] == 40
    assert 0.0 <= evaluation["held_out_anomaly_rate_assuming_normal"] <= 1.0
    assert evaluation["synthetic_stress_probe_detection_rate"] >= 0.9
    assert "not labeled benchmark data" in evaluation["evaluation_note"]
