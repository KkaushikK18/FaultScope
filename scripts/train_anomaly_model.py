"""Train and evaluate a per-service Isolation Forest from historical telemetry.

Usage:
    python scripts/train_anomaly_model.py --service-id <UUID> --days 7

The selected time window is ordered chronologically and split before training:
its earliest 80% is used to fit the model and its latest 20% is held out. The
held-out records are treated as presumed-normal data, not labeled ground truth.
A separate synthetic stress probe checks that the model reacts to severe
multi-metric deviations; it is a smoke check, not a benchmark.
"""

import argparse
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import numpy as np
from dotenv import load_dotenv

# Resolve project-relative settings and imports independently of the caller's CWD.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

# Load environment variables from .env file when running locally.
env_path = PROJECT_ROOT / ".env"
if env_path.exists():
    load_dotenv(env_path)

from app.core.config import get_settings
from app.core.exceptions import InsufficientTrainingDataException
from app.core.logging import get_logger, setup_logging
from app.core.telemetry_limits import MAX_P95_LATENCY_MS
from app.database.connection import SessionLocal
from app.database.models.telemetry import TelemetryRecord
from app.ml.detectors.isolation_forest import IsolationForestDetector
from app.ml.features.feature_extractor import FeatureExtractor
from app.ml.model_loader import ModelLoader

setup_logging()
logger = get_logger(__name__)
settings = get_settings()
VALIDATION_FRACTION = 0.2


def _split_temporal_records(
    records: list[TelemetryRecord],
    *,
    validation_fraction: float = VALIDATION_FRACTION,
) -> tuple[list[TelemetryRecord], list[TelemetryRecord]]:
    """Use older observations for fitting and newer observations for validation."""
    ordered_records = sorted(
        records,
        key=lambda record: (record.timestamp, record.id or 0),
    )
    if len(ordered_records) < 2:
        raise InsufficientTrainingDataException(required=2, available=len(ordered_records))

    validation_count = max(1, math.ceil(len(ordered_records) * validation_fraction))
    split_index = len(ordered_records) - validation_count
    return ordered_records[:split_index], ordered_records[split_index:]


def _make_controlled_stress_probe(features: np.ndarray) -> np.ndarray:
    """Raise several metrics to valid but clearly degraded values for a smoke check."""
    probes = np.array(features, dtype=np.float64, copy=True)
    probes[:, 0] = np.maximum(probes[:, 0], 95.0)
    probes[:, 1] = np.maximum(probes[:, 1], 90.0)
    probes[:, 2] = np.maximum(probes[:, 2], 1_000.0)
    probes[:, 3] = np.maximum(probes[:, 3], 25.0)
    probes[:, 4] = np.minimum(
        np.maximum(probes[:, 4] * 10.0, 3_000.0),
        MAX_P95_LATENCY_MS,
    )
    return probes


def evaluate_detector(
    detector: IsolationForestDetector,
    held_out_features: np.ndarray,
) -> dict[str, float | int | str]:
    """Report presumed-normal holdout behavior and synthetic stress-probe recall."""
    if not detector.is_trained() or detector.model is None or detector.scaler is None:
        raise ValueError("Cannot evaluate an untrained Isolation Forest detector")
    if held_out_features.ndim != 2 or held_out_features.shape[0] == 0:
        raise ValueError("Held-out features must be a non-empty feature matrix")

    normal_predictions = detector.model.predict(
        detector.scaler.transform(held_out_features)
    )
    stress_features = _make_controlled_stress_probe(held_out_features)
    stress_predictions = detector.model.predict(
        detector.scaler.transform(stress_features)
    )

    return {
        "held_out_samples": int(len(normal_predictions)),
        "held_out_anomaly_rate_assuming_normal": float(
            np.mean(normal_predictions == -1)
        ),
        "synthetic_stress_probe_samples": int(len(stress_predictions)),
        "synthetic_stress_probe_detection_rate": float(
            np.mean(stress_predictions == -1)
        ),
        "evaluation_note": (
            "Held-out records are presumed normal; synthetic probes are smoke checks, "
            "not labeled benchmark data or calibrated performance estimates."
        ),
    }


def train_model(
    service_id: str | UUID,
    days: int = 7,
    contamination: float | None = None,
) -> str:
    """Train, evaluate, and persist one Isolation Forest for a service.

    The model is only published after the temporal holdout and synthetic stress
    probe have run successfully. The returned path identifies the immutable
    version saved by :class:`ModelLoader`.
    """
    canonical_service_id = str(UUID(str(service_id)))
    if days < 1:
        raise ValueError("days must be at least 1")

    db = SessionLocal()
    try:
        end_time = datetime.now(timezone.utc)
        start_time = end_time - timedelta(days=days)
        records = (
            db.query(TelemetryRecord)
            .filter(
                TelemetryRecord.service_id == canonical_service_id,
                TelemetryRecord.timestamp >= start_time,
                TelemetryRecord.timestamp <= end_time,
            )
            .order_by(TelemetryRecord.timestamp.asc(), TelemetryRecord.id.asc())
            .all()
        )
        if len(records) < 2:
            raise InsufficientTrainingDataException(
                required=settings.MIN_TRAINING_SAMPLES,
                available=0,
            )

        training_records, held_out_records = _split_temporal_records(records)
        if len(training_records) < settings.MIN_TRAINING_SAMPLES:
            raise InsufficientTrainingDataException(
                required=settings.MIN_TRAINING_SAMPLES,
                available=len(training_records),
            )

        logger.info(
            "Training service %s with %d historical records; holding out %d newer records",
            canonical_service_id,
            len(training_records),
            len(held_out_records),
        )
        feature_extractor = FeatureExtractor()
        training_features = feature_extractor.extract_batch(training_records)
        held_out_features = feature_extractor.extract_batch(held_out_records)

        detector = IsolationForestDetector(contamination=contamination)
        training_stats = detector.train(training_features)
        evaluation = evaluate_detector(detector, held_out_features)

        training_metadata = {
            "service_id": canonical_service_id,
            "training_days": days,
            "training_window": {
                "start": training_records[0].timestamp.isoformat(),
                "end": training_records[-1].timestamp.isoformat(),
            },
            "validation_window": {
                "start": held_out_records[0].timestamp.isoformat(),
                "end": held_out_records[-1].timestamp.isoformat(),
            },
            "n_training_samples": len(training_records),
            "n_validation_samples": len(held_out_records),
            "training_stats": training_stats,
            "evaluation": evaluation,
        }

        model_path = ModelLoader().save_isolation_forest(detector, training_metadata)
        logger.info("Model saved to %s", model_path)
        logger.info("Training evaluation: %s", evaluation)
        return model_path
    finally:
        db.close()


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Train and evaluate a per-service anomaly detection model"
    )
    parser.add_argument(
        "--service-id",
        type=UUID,
        required=True,
        help="Service UUID to train a model for",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=7,
        help="Number of recent days to consider (default: 7)",
    )
    parser.add_argument(
        "--contamination",
        type=float,
        default=None,
        help=f"Expected anomaly rate in (0, 0.5] (default: {settings.ISOLATION_FOREST_CONTAMINATION})",
    )
    args = parser.parse_args()

    if args.days < 1:
        parser.error("--days must be at least 1")
    if args.contamination is not None and not (0 < args.contamination <= 0.5):
        parser.error("--contamination must be greater than 0 and at most 0.5")

    try:
        model_path = train_model(
            service_id=args.service_id,
            days=args.days,
            contamination=args.contamination,
        )
    except InsufficientTrainingDataException as exc:
        logger.error("Cannot train model: %s", exc)
        raise SystemExit(1) from exc
    except Exception as exc:
        logger.exception("Model training failed: %s", exc)
        raise SystemExit(1) from exc

    logger.info("Training completed successfully; model version: %s", model_path)


if __name__ == "__main__":
    main()
