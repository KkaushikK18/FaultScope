"""Focused tests for per-service ML artifact loading and publication."""

import json
import shutil

import joblib
from pathlib import Path
from typing import cast
from uuid import uuid4

import numpy as np
import pytest
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler
from sqlalchemy.orm import Session

from app.ml import model_loader as model_loader_module
from app.ml.detectors.isolation_forest import IsolationForestDetector
from app.core.exceptions import ModelNotFoundException
from app.ml.model_loader import ModelLoader
from app.services import anomaly_service as anomaly_service_module
from app.services.anomaly_service import AnomalyService


def _trained_detector(random_state: int) -> IsolationForestDetector:
    detector = IsolationForestDetector(n_estimators=12, random_state=random_state)
    features = np.array(
        [
            [20.0 + index, 30.0 + index, 10.0 + index, 1.0, 100.0 + index]
            for index in range(20)
        ]
    )
    detector.train(features)
    return detector


def _save_service_model(
    loader: ModelLoader, service_id: str, random_state: int
) -> str:
    return loader.save_isolation_forest(
        _trained_detector(random_state),
        metadata={"service_id": service_id, "n_training_samples": 20},
    )


def test_detector_preserves_zero_random_state():
    assert IsolationForestDetector(random_state=0).random_state == 0


def test_service_uuid_spellings_are_canonicalized_for_metadata_and_lookup(tmp_path):
    loader = ModelLoader(str(tmp_path))
    canonical_id = str(uuid4())
    uppercase_id = canonical_id.upper()

    model_path = Path(_save_service_model(loader, uppercase_id, 23))
    metadata = json.loads((model_path / "metadata.json").read_text(encoding="utf-8"))

    assert metadata["training_metadata"]["service_id"] == canonical_id
    assert loader.get_model_path_for_service(uppercase_id) == model_path
    assert loader.get_model_path_for_service(canonical_id) == model_path
    assert loader.load_isolation_forest(service_id=uppercase_id).random_state == 23


def test_service_load_uses_matching_version_not_global_latest(tmp_path):
    loader = ModelLoader(str(tmp_path))
    first_service = str(uuid4())
    second_service = str(uuid4())
    first_path = _save_service_model(loader, first_service, 17)
    _save_service_model(loader, second_service, 29)

    # The generic pointer now targets the second service's publication.
    assert loader.load_isolation_forest().random_state == 29
    assert loader.load_isolation_forest(service_id=first_service).random_state == 17
    assert loader.get_model_path_for_service(first_service) == Path(first_path)
    assert loader.get_model_path_for_service(str(uuid4())) is None


def test_publication_uses_atomic_pointer_and_reads_legacy_latest_directory(tmp_path):
    loader = ModelLoader(str(tmp_path / "published"))
    service_id = str(uuid4())
    version_path = Path(_save_service_model(loader, service_id, 31))

    pointer_path = loader.model_dir / "isolation_forest_latest.json"
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    assert pointer["model_path"] == version_path.name
    assert version_path.is_dir()
    assert not (loader.model_dir / "isolation_forest_latest").exists()
    assert not list(loader.model_dir.glob(".*.tmp"))

    legacy_root = tmp_path / "legacy"
    legacy_root.mkdir()
    shutil.copytree(version_path, legacy_root / "isolation_forest_latest")
    legacy_loader = ModelLoader(str(legacy_root))
    assert legacy_loader.load_isolation_forest().random_state == 31
    legacy_service_path = legacy_loader.get_model_path_for_service(service_id)
    assert legacy_service_path is not None
    assert legacy_service_path.name == "isolation_forest_latest"
    assert legacy_loader.list_service_models()[0]["available"] is True


def test_relative_model_directory_is_resolved_from_repository_root(tmp_path, monkeypatch):
    repository_root = tmp_path / "repo"
    caller_directory = tmp_path / "caller"
    repository_root.mkdir()
    caller_directory.mkdir()
    monkeypatch.setattr(model_loader_module, "REPOSITORY_ROOT", repository_root)
    monkeypatch.chdir(caller_directory)

    loader = ModelLoader("artifacts/models")

    assert loader.model_dir == repository_root / "artifacts" / "models"
    assert loader.model_dir.is_dir()


def test_anomaly_service_cache_is_shared_and_invalidated_on_new_version(
    tmp_path, monkeypatch
):
    loader = ModelLoader(str(tmp_path))
    service_id = str(uuid4())
    _save_service_model(loader, service_id, 13)
    load_count = 0
    original_load = loader.load_isolation_forest

    def counted_load(*args, **kwargs):
        nonlocal load_count
        load_count += 1
        return original_load(*args, **kwargs)

    monkeypatch.setattr(loader, "load_isolation_forest", counted_load)
    monkeypatch.setattr(anomaly_service_module, "ModelLoader", lambda: loader)

    first_service = AnomalyService(db=cast(Session, None))
    first_service._load_ml_model(service_id)
    first_detector = first_service.ml_detector
    assert first_detector is not None

    second_service = AnomalyService(db=cast(Session, None))
    second_service._load_ml_model(service_id)
    assert second_service.ml_detector is first_detector
    assert load_count == 1

    _save_service_model(loader, service_id, 37)
    second_service._load_ml_model(service_id)
    assert second_service.ml_detector is not None
    assert second_service.ml_detector is not first_detector
    assert second_service.ml_detector.random_state == 37
    assert load_count == 2

    assert second_service.reload_ml_model(service_id)
    assert second_service.ml_detector is not None
    assert load_count == 3


def test_missing_or_corrupt_service_artifact_falls_back_to_rules(tmp_path, monkeypatch):
    loader = ModelLoader(str(tmp_path))
    valid_service_id = str(uuid4())
    _save_service_model(loader, valid_service_id, 43)
    model_path = loader.get_model_path_for_service(valid_service_id)
    assert model_path is not None
    corrupt_model = model_path / "model.joblib"
    corrupt_model.write_bytes(b"not a joblib artifact")

    monkeypatch.setattr(anomaly_service_module, "ModelLoader", lambda: loader)
    service = AnomalyService(db=cast(Session, None))

    service._load_ml_model(str(uuid4()))
    assert service.ml_detector is None
    assert service._select_detector(use_ml=True) is service.rule_detector

    service._load_ml_model(valid_service_id)
    assert service.ml_detector is None
    assert service._select_detector(use_ml=True) is service.rule_detector


def test_model_loader_rejects_artifacts_with_wrong_feature_count(tmp_path):
    loader = ModelLoader(str(tmp_path))
    service_id = str(uuid4())
    model_path = Path(_save_service_model(loader, service_id, 39))

    wrong_shape = np.random.default_rng(5).normal(size=(32, 4))
    scaler = StandardScaler().fit(wrong_shape)
    model = IsolationForest(n_estimators=12, random_state=5).fit(
        scaler.transform(wrong_shape)
    )
    joblib.dump(model, model_path / "model.joblib")
    joblib.dump(scaler, model_path / "scaler.joblib")

    with pytest.raises(ModelNotFoundException, match="five-feature v0.1 contract"):
        loader.load_isolation_forest(service_id=service_id)
    assert loader.list_service_models()[0]["available"] is False


def test_detector_info_marks_corrupt_artifact_unavailable(tmp_path, monkeypatch):
    loader = ModelLoader(str(tmp_path))
    service_id = str(uuid4())
    model_path = Path(_save_service_model(loader, service_id, 41))
    (model_path / "model.joblib").write_bytes(b"corrupt artifact")
    monkeypatch.setattr(anomaly_service_module, "ModelLoader", lambda: loader)

    info = AnomalyService(db=cast(Session, None)).get_detector_info()

    assert info["ml_based"]["available"] is False
    assert info["ml_based"]["trained"] is False
    assert info["ml_based"]["services"][0]["available"] is False


def test_detector_info_reports_service_scoped_models(tmp_path, monkeypatch):
    loader = ModelLoader(str(tmp_path))
    service_id = str(uuid4())
    _save_service_model(loader, service_id, 47)
    monkeypatch.setattr(anomaly_service_module, "ModelLoader", lambda: loader)

    service = AnomalyService(db=cast(Session, None))
    info = service.get_detector_info(service_id=service_id)

    assert info["ml_based"]["available"] is True
    assert info["ml_based"]["service_id"] == service_id
    assert info["ml_based"]["services"][0]["service_id"] == service_id
    assert info["rule_based"]["available"] is True

    assert service.reload_ml_model()
    reloaded_info = service.get_detector_info()
    assert reloaded_info["ml_based"]["service_id"] is None
    assert reloaded_info["ml_based"]["services"][0]["service_id"] == service_id


def test_service_scoped_detector_info_does_not_borrow_another_services_model(
    tmp_path, monkeypatch
):
    loader = ModelLoader(str(tmp_path))
    _save_service_model(loader, str(uuid4()), 53)
    monkeypatch.setattr(anomaly_service_module, "ModelLoader", lambda: loader)

    requested_service_id = str(uuid4())
    info = AnomalyService(db=cast(Session, None)).get_detector_info(
        service_id=requested_service_id
    )

    assert info["ml_based"]["available"] is False
    assert info["ml_based"]["trained"] is False
    assert info["ml_based"]["name"] is None
    assert info["ml_based"]["services"][0]["available"] is True
