"""
Model Loader - Handles model persistence and loading.

Provides utilities for saving and loading trained ML models and their
associated preprocessing artifacts (scalers, etc.).
"""

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import joblib

from app.core.config import get_settings
from app.core.exceptions import ModelNotFoundException
from app.core.logging import get_logger
from app.ml.detectors.isolation_forest import IsolationForestDetector

logger = get_logger(__name__)
settings = get_settings()
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


class ModelLoader:
    """Save, discover, and load immutable versions of trained models."""

    def __init__(self, model_dir: str | None = None):
        """Initialize with a configured directory, resolved from the repo root."""
        configured_path = Path(model_dir or settings.MODEL_PATH).expanduser()
        if not configured_path.is_absolute():
            configured_path = REPOSITORY_ROOT / configured_path
        self.model_dir = configured_path.resolve()
        self.model_dir.mkdir(parents=True, exist_ok=True)
        logger.info("Model directory: %s", self.model_dir)

    @staticmethod
    def _canonical_service_id(service_id: Any) -> str:
        """Normalize valid UUID spellings to PostgreSQL's canonical form."""
        try:
            return str(UUID(str(service_id)))
        except (AttributeError, TypeError, ValueError):
            return str(service_id)

    @staticmethod
    def _metadata_service_id(metadata: dict[str, Any]) -> str | None:
        training_metadata = metadata.get("training_metadata") or {}
        if not isinstance(training_metadata, dict):
            training_metadata = {}
        service_id = training_metadata.get("service_id")
        if service_id is None:
            service_id = metadata.get("service_id")
        return (
            ModelLoader._canonical_service_id(service_id)
            if service_id is not None
            else None
        )

    def _service_pointer_path(self, model_name: str, service_id: str) -> Path:
        canonical_service_id = self._canonical_service_id(service_id)
        digest = hashlib.sha256(canonical_service_id.encode("utf-8")).hexdigest()[:20]
        return self.model_dir / f"{model_name}_service_{digest}_latest.json"

    def _latest_pointer_path(self, model_name: str) -> Path:
        return self.model_dir / f"{model_name}_latest.json"

    def _read_metadata(self, model_path: Path) -> dict[str, Any] | None:
        metadata_file = model_path / "metadata.json"
        try:
            with metadata_file.open("r", encoding="utf-8") as file:
                metadata = json.load(file)
            if not isinstance(metadata, dict):
                raise TypeError("metadata must be a JSON object")
            return metadata
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Unable to read model metadata at %s: %s", metadata_file, exc)
            return None

    def _resolve_pointer(self, pointer_path: Path) -> Path | None:
        """Resolve a pointer only to a directory inside the model root."""
        try:
            with pointer_path.open("r", encoding="utf-8") as file:
                pointer = json.load(file)
            if not isinstance(pointer, dict):
                raise TypeError("pointer must be a JSON object")
            relative_path = pointer.get("model_path")
            if not isinstance(relative_path, str) or not relative_path:
                raise TypeError("pointer has no model_path")
            model_path = (self.model_dir / relative_path).resolve()
            model_path.relative_to(self.model_dir)
            if not model_path.is_dir():
                raise FileNotFoundError(model_path)
            return model_path
        except FileNotFoundError:
            return None
        except (
            OSError,
            UnicodeError,
            json.JSONDecodeError,
            AttributeError,
            TypeError,
            ValueError,
        ) as exc:
            logger.warning("Unable to resolve model pointer %s: %s", pointer_path, exc)
            return None

    def _publish_pointer(self, pointer_path: Path, model_path: Path) -> None:
        """Atomically replace a JSON pointer on the same filesystem."""
        pointer_data = {
            "model_path": model_path.name,
            "published_at": datetime.now(UTC).isoformat(),
        }
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.model_dir,
                prefix=f".{pointer_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as file:
                temporary_path = Path(file.name)
                json.dump(pointer_data, file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary_path, pointer_path)
        except Exception:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise

    def save_isolation_forest(
        self,
        detector: IsolationForestDetector,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Save a trained model version and atomically publish its pointers."""
        if not detector.is_trained():
            raise ValueError("Cannot save untrained detector")

        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        model_name = f"{detector.name}_{timestamp}_{uuid4().hex[:8]}"
        model_path = self.model_dir / model_name
        model_path.mkdir(parents=True, exist_ok=False)

        joblib.dump(detector.model, model_path / "model.joblib")
        joblib.dump(detector.scaler, model_path / "scaler.joblib")

        model_metadata = {
            "model_name": detector.name,
            "model_type": "isolation_forest",
            "saved_at": datetime.now(UTC).isoformat(),
            "parameters": {
                "contamination": detector.contamination,
                "n_estimators": detector.n_estimators,
                "random_state": detector.random_state,
            },
            "score_statistics": {
                "score_min": detector.score_min,
                "score_max": detector.score_max,
            },
            "model_info": detector.get_model_info(),
        }
        if metadata:
            normalized_metadata = dict(metadata)
            if normalized_metadata.get("service_id") is not None:
                normalized_metadata["service_id"] = self._canonical_service_id(
                    normalized_metadata["service_id"]
                )
            model_metadata["training_metadata"] = normalized_metadata

        metadata_file = model_path / "metadata.json"
        with metadata_file.open("w", encoding="utf-8") as file:
            json.dump(model_metadata, file, indent=2)
            file.flush()
            os.fsync(file.fileno())

        # Publish only after every immutable version artifact is complete.
        self._publish_pointer(self._latest_pointer_path(detector.name), model_path)
        service_id = self._metadata_service_id(model_metadata)
        if service_id is not None:
            self._publish_pointer(
                self._service_pointer_path(detector.name, service_id), model_path
            )

        logger.info("Saved model version to %s", model_path)
        return str(model_path)

    def _model_path_for_latest(self, model_name: str) -> Path | None:
        pointer_path = self._latest_pointer_path(model_name)
        model_path = self._resolve_pointer(pointer_path)
        if model_path is not None:
            return model_path

        # Read artifacts published by older releases that copied into *_latest.
        legacy_path = self.model_dir / f"{model_name}_latest"
        return legacy_path if legacy_path.is_dir() else None

    def get_model_path_for_service(self, service_id: str) -> Path | None:
        """Find the newest model whose training metadata matches this service."""
        service_id = self._canonical_service_id(service_id)
        pointer_path = self._service_pointer_path("isolation_forest", service_id)
        pointed_path = self._resolve_pointer(pointer_path)
        if pointed_path is not None:
            metadata = self._read_metadata(pointed_path)
            if metadata and self._metadata_service_id(metadata) == service_id:
                return pointed_path
            logger.warning(
                "Ignoring service model pointer %s: service metadata mismatch or invalid",
                pointer_path,
            )

        versioned_matches = []
        legacy_matches = []
        for model in self.list_models():
            if model.get("service_id") != service_id:
                continue
            path = self.model_dir / model["path"]
            if path.name.endswith("_latest"):
                legacy_matches.append((model, path))
            else:
                versioned_matches.append((model, path))

        candidates = versioned_matches or legacy_matches
        if not candidates:
            return None
        model, path = max(
            candidates,
            key=lambda item: (
                item[0].get("saved_at") or "",
                item[1].stat().st_mtime_ns if item[1].exists() else 0,
            ),
        )
        return path if path.is_dir() else None

    def list_models(self) -> list:
        """List model directories with readable metadata, skipping corrupt entries."""
        models = []
        try:
            paths = list(self.model_dir.iterdir())
        except OSError as exc:
            logger.warning("Unable to list model directory %s: %s", self.model_dir, exc)
            return models

        for path in paths:
            if not path.is_dir():
                continue
            metadata = self._read_metadata(path)
            if metadata is None:
                continue
            models.append(
                {
                    "path": path.name,
                    "model_name": metadata.get("model_name"),
                    "model_type": metadata.get("model_type"),
                    "saved_at": metadata.get("saved_at"),
                    "service_id": self._metadata_service_id(metadata),
                }
            )
        return sorted(
            models,
            key=lambda model: (model.get("saved_at") or ""),
            reverse=True,
        )

    def list_service_ids(self) -> list:
        """Return distinct service IDs represented by saved artifacts."""
        service_ids = {
            model["service_id"]
            for model in self.list_models()
            if model.get("service_id") is not None
        }
        return sorted(service_ids)

    def list_service_models(self) -> list:
        """Summarize service models, including legacy artifacts, by loadability."""
        summaries = []
        seen_service_ids = set()
        for model in self.list_models():
            service_id = model.get("service_id")
            if service_id is None or service_id in seen_service_ids:
                continue
            seen_service_ids.add(service_id)
            try:
                self.load_isolation_forest(service_id=service_id)
                available = True
            except Exception as exc:
                logger.warning(
                    "Unable to load model for service %s; reporting unavailable: %s",
                    service_id,
                    exc,
                )
                available = False
            summaries.append(
                {
                    "service_id": service_id,
                    "model_name": model.get("model_name"),
                    "saved_at": model.get("saved_at"),
                    "available": available,
                }
            )
        return summaries

    def load_isolation_forest(
        self,
        model_name: str | None = None,
        use_latest: bool = True,
        service_id: str | None = None,
    ) -> IsolationForestDetector:
        """Load an immutable model version, optionally scoped to a service."""
        if service_id is not None:
            model_path = self.get_model_path_for_service(str(service_id))
            if model_path is None:
                raise ModelNotFoundException(f"isolation_forest for service {service_id}")
        elif model_name:
            requested_path = Path(model_name)
            model_path = (
                requested_path
                if requested_path.is_absolute()
                else self.model_dir / requested_path
            )
            model_path = model_path.resolve()
        elif use_latest:
            model_path = self._model_path_for_latest("isolation_forest")
            if model_path is None:
                raise ModelNotFoundException(str(self._latest_pointer_path("isolation_forest")))
        else:
            raise ValueError("Must provide model_name, service_id, or use_latest=True")

        if not model_path.is_dir():
            raise ModelNotFoundException(str(model_path))

        try:
            metadata = self._read_metadata(model_path)
            if metadata is None:
                raise ValueError("metadata is missing or invalid")
            parameters = metadata.get("parameters") or {}
            score_statistics = metadata.get("score_statistics") or {}

            detector = IsolationForestDetector(
                name=metadata.get("model_name") or "isolation_forest",
                contamination=parameters.get("contamination"),
                n_estimators=parameters.get("n_estimators"),
                random_state=parameters.get("random_state"),
            )

            model_file = model_path / "model.joblib"
            scaler_file = model_path / "scaler.joblib"
            if not model_file.is_file():
                raise FileNotFoundError(f"Model file not found: {model_file}")
            if not scaler_file.is_file():
                raise FileNotFoundError(f"Scaler file not found: {scaler_file}")

            detector.model = joblib.load(model_file)
            detector.scaler = joblib.load(scaler_file)
            detector.score_min = score_statistics.get("score_min")
            detector.score_max = score_statistics.get("score_max")
            if not detector.is_trained():
                raise ValueError("model or scaler artifact is empty")
            if not callable(getattr(detector.model, "predict", None)) or not callable(
                getattr(detector.model, "decision_function", None)
            ):
                raise TypeError("model artifact does not support Isolation Forest inference")
            if not callable(getattr(detector.scaler, "transform", None)):
                raise TypeError("scaler artifact does not support feature transformation")

            model_feature_count = getattr(detector.model, "n_features_in_", None)
            scaler_feature_count = getattr(detector.scaler, "n_features_in_", None)
            if model_feature_count != scaler_feature_count:
                raise ValueError("model and scaler feature counts do not match")
            if model_feature_count != 5:
                raise ValueError(
                    "model and scaler artifacts must match the five-feature v0.1 contract"
                )
        except Exception as exc:
            logger.exception("Unable to load model artifacts from %s", model_path)
            raise ModelNotFoundException(f"{model_path}: {exc}") from exc

        logger.info("Successfully loaded %s from %s", detector.name, model_path)
        return detector

    def delete_model(self, model_name: str) -> None:
        """Delete a saved model directory."""
        model_path = self.model_dir / model_name
        if model_path.exists():
            import shutil

            shutil.rmtree(model_path)
            logger.info("Deleted model: %s", model_path)
        else:
            logger.warning("Model not found: %s", model_path)
