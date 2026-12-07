"""
Anomaly Service - Business logic for anomaly detection and management.

Orchestrates the anomaly detection pipeline:
1. Extract features from telemetry
2. Run detection (rule-based or ML)
3. Persist anomaly results
4. Query historical anomalies
"""

from pathlib import Path
from threading import RLock
from typing import Dict, List, Optional, Tuple
from datetime import datetime
from uuid import UUID
from sqlalchemy.orm import Session
from sqlalchemy import desc

from app.database.models.anomaly import AnomalyResult
from app.database.models.telemetry import TelemetryRecord
from app.schemas.anomaly import AnomalyResultCreate, AnomalyQueryParams
from app.ml.features.feature_extractor import FeatureExtractor
from app.ml.detectors.base_detector import BaseDetector
from app.ml.detectors.rule_based import RuleBasedDetector
from app.ml.detectors.isolation_forest import IsolationForestDetector
from app.ml.model_loader import ModelLoader

from app.core.logging import get_logger
from app.services.service_manager import ServiceManager
from app.services.incident_service import IncidentService
from app.core.config import get_settings

logger = get_logger(__name__)
settings = get_settings()

# Request-scoped AnomalyService instances share immutable loaded model versions.
_ML_DETECTOR_CACHE: Dict[Tuple[str, str], Tuple[tuple, IsolationForestDetector]] = {}
_ML_DETECTOR_CACHE_LOCK = RLock()


def _model_fingerprint(model_path: Path) -> tuple:
    artifact_stats = []
    for artifact_name in ("metadata.json", "model.joblib", "scaler.joblib"):
        artifact = model_path / artifact_name
        stat = artifact.stat()
        artifact_stats.append((artifact_name, stat.st_mtime_ns, stat.st_size))
    return (str(model_path.resolve()), *artifact_stats)


def _get_cached_ml_detector(
    model_loader: ModelLoader,
    service_id: str,
    force_reload: bool = False,
) -> Optional[IsolationForestDetector]:
    cache_key = (str(model_loader.model_dir.resolve()), str(service_id))
    with _ML_DETECTOR_CACHE_LOCK:
        if force_reload:
            _ML_DETECTOR_CACHE.pop(cache_key, None)

        try:
            model_path = model_loader.get_model_path_for_service(str(service_id))
            if model_path is None:
                _ML_DETECTOR_CACHE.pop(cache_key, None)
                return None
            fingerprint = _model_fingerprint(model_path)
        except Exception:
            logger.exception("Unable to resolve model for service %s", service_id)
            _ML_DETECTOR_CACHE.pop(cache_key, None)
            return None

        cached = _ML_DETECTOR_CACHE.get(cache_key)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]

        try:
            detector = model_loader.load_isolation_forest(model_name=model_path.name)
        except Exception:
            logger.exception(
                "Unable to load ML model for service %s from %s",
                service_id,
                model_path,
            )
            _ML_DETECTOR_CACHE.pop(cache_key, None)
            return None

        _ML_DETECTOR_CACHE[cache_key] = (fingerprint, detector)
        return detector


class AnomalyService:
    """
    Service for anomaly detection operations.
    
    Manages detector selection, anomaly detection, and result persistence.
    """
    
    def __init__(self, db: Session):
        """
        Initialize anomaly service.
        
        Args:
            db: SQLAlchemy database session
        """
        self.db = db
        self.service_manager = ServiceManager(db)
        self.incident_service = IncidentService(db)
        self.feature_extractor = FeatureExtractor()
        self.model_loader = ModelLoader()
        
        # Initialize detectors
        self.rule_detector = RuleBasedDetector()
        self.ml_detector: Optional[IsolationForestDetector] = None
        
        self._ml_service_id: Optional[str] = None

    def _load_ml_model(self, service_id: str) -> None:
        """Load only a model trained for this telemetry service."""
        self.ml_detector = _get_cached_ml_detector(self.model_loader, str(service_id))
        self._ml_service_id = str(service_id) if self.ml_detector is not None else None
        if self.ml_detector is None:
            logger.info(
                "No usable ML model for service %s; using the rule-based detector",
                service_id,
            )
        else:
            logger.info("Loaded ML detector for service %s", service_id)
    
    def detect_from_telemetry(
        self,
        telemetry: TelemetryRecord,
        use_ml: bool = True
    ) -> AnomalyResult:
        """
        Detect anomalies from a telemetry record and persist result.
        
        Args:
            telemetry: TelemetryRecord to analyze
            use_ml: If True, use ML detector if available; otherwise use rule-based
        
        Returns:
            AnomalyResult: Persisted anomaly result
        """
        # Extract features
        features = self.feature_extractor.extract_from_telemetry(telemetry)
        
        # Resolve ML lazily because the service ID is only known from telemetry.
        if use_ml:
            self._load_ml_model(str(telemetry.service_id))

        # Select detector
        detector = self._select_detector(use_ml)
        
        # Run detection
        result = detector.detect(features)
        
        # Create anomaly result
        anomaly_data = AnomalyResultCreate(
            service_id=telemetry.service_id,
            timestamp=telemetry.timestamp,
            is_anomaly=result.is_anomaly,
            anomaly_score=result.anomaly_score,
            model_name=result.model_name,
            detection_metadata=result.detection_metadata
        )
        
        anomaly_result = self._persist_anomaly_result(anomaly_data)
        
        try:
            if result.is_anomaly:
                self.incident_service.create_or_update_from_anomaly(
                    anomaly_result,
                    commit=False,
                )
                logger.info(
                    f"Anomaly detected for service {telemetry.service_id} "
                    f"using {detector.get_name()}"
                )
            self.db.commit()
            self.db.refresh(anomaly_result)
        except Exception:
            self.db.rollback()
            raise
        
        return anomaly_result
    
    def _select_detector(self, use_ml: bool) -> BaseDetector:
        """
        Select appropriate detector based on availability and preference.
        
        Args:
            use_ml: Prefer ML detector if available
        
        Returns:
            BaseDetector: Selected detector
        """
        if use_ml and self.ml_detector and self.ml_detector.is_trained():
            return self.ml_detector
        
        logger.info("Using rule-based detector")
        return self.rule_detector
    
    def _persist_anomaly_result(
        self,
        anomaly_data: AnomalyResultCreate
    ) -> AnomalyResult:
        """
        Persist anomaly result to database.
        
        Args:
            anomaly_data: Anomaly result data
        
        Returns:
            AnomalyResult: Persisted result
        """
        anomaly = AnomalyResult(
            service_id=anomaly_data.service_id,
            timestamp=anomaly_data.timestamp,
            is_anomaly=anomaly_data.is_anomaly,
            anomaly_score=anomaly_data.anomaly_score,
            model_name=anomaly_data.model_name,
            detection_metadata=anomaly_data.detection_metadata or {}
        )
        
        self.db.add(anomaly)
        self.db.flush()
        
        return anomaly
    
    def query_anomalies(
        self,
        service_id: UUID,
        params: AnomalyQueryParams
    ) -> List[AnomalyResult]:
        """
        Query anomaly results for a service.
        
        Args:
            service_id: Service UUID
            params: Query parameters
        
        Returns:
            List[AnomalyResult]: Anomaly results
        
        Raises:
            ServiceNotFoundException: If service doesn't exist
        """
        # Validate service exists
        self.service_manager.get_service_by_id(service_id)
        
        # Build query
        query = self.db.query(AnomalyResult).filter(
            AnomalyResult.service_id == service_id
        )
        
        # Filter by anomalies only if requested
        if params.anomalies_only:
            query = query.filter(AnomalyResult.is_anomaly == True)
        
        # Apply time filters
        if params.start_time:
            query = query.filter(AnomalyResult.timestamp >= params.start_time)
        
        if params.end_time:
            query = query.filter(AnomalyResult.timestamp <= params.end_time)
        
        # Order by timestamp (most recent first)
        query = query.order_by(desc(AnomalyResult.timestamp))
        
        # Apply pagination
        results = query.offset(params.offset).limit(params.limit).all()
        
        logger.info(
            f"Retrieved {len(results)} anomaly results for service {service_id}"
        )
        return results
    
    def count_anomalies(
        self,
        service_id: UUID,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        anomalies_only: bool = True
    ) -> int:
        """
        Count anomaly results for a service.
        
        Args:
            service_id: Service UUID
            start_time: Optional start time filter
            end_time: Optional end time filter
            anomalies_only: If True, count only detected anomalies
        
        Returns:
            int: Number of anomaly results
        """
        self.service_manager.get_service_by_id(service_id)

        query = self.db.query(AnomalyResult).filter(
            AnomalyResult.service_id == service_id
        )
        
        if anomalies_only:
            query = query.filter(AnomalyResult.is_anomaly == True)
        
        if start_time:
            query = query.filter(AnomalyResult.timestamp >= start_time)
        
        if end_time:
            query = query.filter(AnomalyResult.timestamp <= end_time)
        
        return query.count()
    
    def get_detector_info(self, service_id: Optional[str] = None) -> dict:
        """
        Get information about available detectors.
        
        Returns:
            dict: Detector information
        """
        if service_id is not None:
            self._load_ml_model(str(service_id))

        service_models = self.model_loader.list_service_models()
        loaded_for_current_service = self.ml_detector is not None
        available_for_any_service = any(model["available"] for model in service_models)
        ml_available = (
            loaded_for_current_service
            if service_id is not None
            else available_for_any_service
        )
        ml_info = {
            "available": ml_available,
            "trained": ml_available,
            "name": self.ml_detector.get_name()
            if self.ml_detector
            else (
                "isolation_forest"
                if available_for_any_service and service_id is None
                else None
            ),
            "info": self.ml_detector.get_model_info() if self.ml_detector else None,
            "service_id": self._ml_service_id,
            "services": service_models,
        }
        info = {
            "rule_based": {
                "available": True,
                "trained": self.rule_detector.is_trained(),
                "name": self.rule_detector.get_name(),
                "thresholds": self.rule_detector.get_thresholds()
            },
            "ml_based": ml_info
        }
        
        return info
    
    def reload_ml_model(self, service_id: Optional[str] = None) -> bool:
        """
        Reload the ML model from disk.
        
        Useful after training a new model.
        
        Returns:
            bool: True if model loaded successfully
        """
        if service_id is not None:
            detector = _get_cached_ml_detector(
                self.model_loader, str(service_id), force_reload=True
            )
            self.ml_detector = detector
            self._ml_service_id = str(service_id) if detector is not None else None
            return detector is not None

        model_dir_key = str(self.model_loader.model_dir.resolve())
        with _ML_DETECTOR_CACHE_LOCK:
            stale_keys = [
                cache_key
                for cache_key in _ML_DETECTOR_CACHE
                if cache_key[0] == model_dir_key
            ]
            for cache_key in stale_keys:
                _ML_DETECTOR_CACHE.pop(cache_key, None)

        loaded_any = False
        for known_service_id in self.model_loader.list_service_ids():
            detector = _get_cached_ml_detector(
                self.model_loader, known_service_id, force_reload=True
            )
            loaded_any = loaded_any or detector is not None

        # There is no single selected service in a service-less reload request.
        self.ml_detector = None
        self._ml_service_id = None
        return loaded_any
