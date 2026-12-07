"""
Isolation Forest Detector - ML-based anomaly detection.

Uses scikit-learn's Isolation Forest algorithm to detect anomalies
in telemetry data. Handles training, inference, and model persistence.
"""

from typing import Optional, Dict, Any
import numpy as np
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler

from app.ml.detectors.base_detector import BaseDetector, AnomalyDetectionResult
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.exceptions import ModelNotFoundException

logger = get_logger(__name__)
settings = get_settings()


class IsolationForestDetector(BaseDetector):
    """
    Isolation Forest anomaly detector.

    Isolation Forest's decision function is not a probability. FaultScope maps
    it through a fixed logistic transform centered at the model decision boundary
    so scores remain comparable for new observations outside the training range.
    """

    SCORE_NORMALIZATION_SCALE = 0.1
    
    def __init__(
        self,
        name: str = "isolation_forest",
        contamination: Optional[float] = None,
        n_estimators: Optional[int] = None,
        random_state: Optional[int] = None
    ):
        """
        Initialize Isolation Forest detector.
        
        Args:
            name: Detector name
            contamination: Expected proportion of anomalies [0, 0.5]
            n_estimators: Number of trees
            random_state: Random seed for reproducibility
        """
        super().__init__(name)
        
        # Use config defaults if not provided
        self.contamination = (
            contamination
            if contamination is not None
            else settings.ISOLATION_FOREST_CONTAMINATION
        )
        self.n_estimators = (
            n_estimators
            if n_estimators is not None
            else settings.ISOLATION_FOREST_N_ESTIMATORS
        )
        self.random_state = (
            random_state
            if random_state is not None
            else settings.ISOLATION_FOREST_RANDOM_STATE
        )
        if not (0 < self.contamination <= 0.5):
            raise ValueError("contamination must be greater than 0 and at most 0.5")
        if self.n_estimators < 1:
            raise ValueError("n_estimators must be a positive integer")
        
        # Initialize model and scaler
        self.model: Optional[IsolationForest] = None
        self.scaler: Optional[StandardScaler] = None
        
        # Keep the training score range for diagnostics/model metadata.
        self.score_min: Optional[float] = None
        self.score_max: Optional[float] = None
        
        logger.info(
            f"Initialized {self.name} with contamination={self.contamination}, "
            f"n_estimators={self.n_estimators}, random_state={self.random_state}"
        )
    
    @staticmethod
    def _as_feature_matrix(features: np.ndarray, *, allow_single: bool) -> np.ndarray:
        """Coerce and validate the fixed v0.1 five-feature input contract."""
        try:
            matrix = np.asarray(features, dtype=np.float64)
        except (OverflowError, TypeError, ValueError) as exc:
            raise ValueError("Features must be finite numeric values") from exc

        if matrix.ndim == 1:
            if not allow_single:
                raise ValueError("Training features must be a two-dimensional matrix")
            matrix = matrix.reshape(1, -1)
        if matrix.ndim != 2 or matrix.shape[1] != 5 or matrix.shape[0] == 0:
            raise ValueError("Features must have shape (n_samples, 5) with at least one row")
        if not np.isfinite(matrix).all():
            raise ValueError("Features must be finite numeric values")
        return matrix

    def train(self, features: np.ndarray) -> Dict[str, Any]:
        """
        Train the Isolation Forest model.
        
        Args:
            features: Training feature matrix of shape (n_samples, n_features)
        
        Returns:
            Dict with training statistics
        """
        features = self._as_feature_matrix(features, allow_single=False)
        if features.shape[0] < 2:
            raise ValueError("Isolation Forest training requires at least two samples")

        logger.info(f"Training {self.name} on {features.shape[0]} samples...")
        
        # Initialize scaler and normalize features
        self.scaler = StandardScaler()
        features_scaled = self.scaler.fit_transform(features)
        
        # Initialize and train model
        self.model = IsolationForest(
            contamination=self.contamination,
            n_estimators=self.n_estimators,
            random_state=self.random_state,
            n_jobs=-1  # Use all CPU cores
        )
        
        self.model.fit(features_scaled)
        
        # Compute score statistics for normalization
        scores = self.model.decision_function(features_scaled)
        self.score_min = float(scores.min())
        self.score_max = float(scores.max())
        
        # Training statistics
        predictions = self.model.predict(features_scaled)
        n_anomalies = np.sum(predictions == -1)
        
        stats = {
            "n_samples": features.shape[0],
            "n_features": features.shape[1],
            "n_anomalies_in_training": int(n_anomalies),
            "anomaly_rate": float(n_anomalies / features.shape[0]),
            "score_range": (self.score_min, self.score_max)
        }
        
        logger.info(f"Training complete: {stats}")
        return stats
    
    def detect(self, features: np.ndarray) -> AnomalyDetectionResult:
        """
        Detect anomalies using trained Isolation Forest.
        
        Args:
            features: Feature vector or matrix
        
        Returns:
            AnomalyDetectionResult
        
        Raises:
            ModelNotFoundException: If model not trained
        """
        if not self.is_trained():
            raise ModelNotFoundException(self.name)

        features = self._as_feature_matrix(features, allow_single=True)
        
        # Scale features
        features_scaled = self.scaler.transform(features)
        
        # Predict
        predictions = self.model.predict(features_scaled)
        raw_scores = self.model.decision_function(features_scaled)
        
        # For single sample
        if len(predictions) == 1:
            is_anomaly = bool(predictions[0] == -1)
            raw_score = float(raw_scores[0])
            
            # Normalize score to [0, 1]
            # Isolation Forest: lower scores = more anomalous
            # We invert and normalize: higher scores = more anomalous
            normalized_score = self._normalize_score(raw_score)
            
            metadata = {
                "raw_score": raw_score,
                "normalized_score": normalized_score,
                "prediction": int(predictions[0]),
                "feature_values": features[0].tolist(),
                "score_range": (self.score_min, self.score_max)
            }
            
            if is_anomaly:
                logger.info(
                    f"Isolation Forest anomaly detected: "
                    f"score={normalized_score:.3f}, raw_score={raw_score:.3f}"
                )
            
            return AnomalyDetectionResult(
                is_anomaly=is_anomaly,
                anomaly_score=normalized_score,
                model_name=self.name,
                detection_metadata=metadata
            )
        
        # Batch prediction - return result for last sample
        logger.warning("Batch detection - returning result for last sample")
        is_anomaly = bool(predictions[-1] == -1)
        raw_score = float(raw_scores[-1])
        normalized_score = self._normalize_score(raw_score)
        
        metadata = {
            "raw_score": raw_score,
            "normalized_score": normalized_score,
            "batch_size": len(predictions),
            "batch_anomalies": int(np.sum(predictions == -1))
        }
        
        return AnomalyDetectionResult(
            is_anomaly=is_anomaly,
            anomaly_score=normalized_score,
            model_name=self.name,
            detection_metadata=metadata
        )
    
    def _normalize_score(self, raw_score: float) -> float:
        """
        Map the decision function to a relative [0, 1] anomaly indicator.

        The logistic transform is centered at the Isolation Forest decision
        boundary (raw score 0): negative values move above 0.5 and positive
        values below 0.5. A fixed scale prevents min/max clipping against the
        training window, and this output is not a calibrated probability.
        
        Args:
            raw_score: Raw Isolation Forest decision function output
        
        Returns:
            float: Normalized score in [0, 1]
        """
        if not np.isfinite(raw_score):
            raise ValueError("Isolation Forest decision score must be finite")

        scaled_score = np.clip(
            raw_score / self.SCORE_NORMALIZATION_SCALE,
            -60.0,
            60.0,
        )
        return float(1.0 / (1.0 + np.exp(scaled_score)))
    
    def is_trained(self) -> bool:
        """
        Check if model is trained.
        
        Returns:
            bool: True if model and scaler are available
        """
        return self.model is not None and self.scaler is not None
    
    def get_model_info(self) -> Dict[str, Any]:
        """
        Get model information.
        
        Returns:
            Dict with model parameters and statistics
        """
        if not self.is_trained():
            return {"trained": False}
        
        return {
            "trained": True,
            "contamination": self.contamination,
            "n_estimators": self.n_estimators,
            "random_state": self.random_state,
            "score_range": (self.score_min, self.score_max),
            "score_normalization": "logistic_decision_function_v1",
            "score_normalization_scale": self.SCORE_NORMALIZATION_SCALE,
            "n_features": self.model.n_features_in_
        }
