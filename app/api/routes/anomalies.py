"""
Anomaly detection API routes.

Provides REST endpoints for querying anomaly detection results
and detector information.
"""

from typing import List
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, status, Query
from pydantic import AwareDatetime
from sqlalchemy.orm import Session

from app.schemas.anomaly import AnomalyResultResponse, AnomalyQueryParams
from app.services.anomaly_service import AnomalyService
from app.api.dependencies import get_database_session, raise_if_database_unavailable
from app.core.exceptions import ServiceNotFoundException
from app.core.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(
    prefix="/anomalies",
    tags=["anomalies"]
)


@router.get(
    "/{service_id}",
    response_model=List[AnomalyResultResponse],
    summary="Query anomalies",
    description="Query anomaly detection results for a service"
)
def query_anomalies(
    service_id: UUID,
    start_time: AwareDatetime | None = Query(
        None, description="Start time (timezone-aware ISO 8601 format)"
    ),
    end_time: AwareDatetime | None = Query(
        None, description="End time (timezone-aware ISO 8601 format)"
    ),
    anomalies_only: bool = Query(True, description="Return only detected anomalies"),
    limit: int = Query(100, ge=1, le=1000, description="Maximum records"),
    offset: int = Query(0, ge=0, description="Records to skip"),
    db: Session = Depends(get_database_session)
):
    """
    Query anomaly detection results.
    
    Returns historical anomaly detection results with optional time-range filtering.
    """
    try:
        params = AnomalyQueryParams(
            start_time=start_time,
            end_time=end_time,
            anomalies_only=anomalies_only,
            limit=limit,
            offset=offset
        )
        
        service = AnomalyService(db)
        results = service.query_anomalies(service_id, params)
        return results
        
    except ServiceNotFoundException as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )
    except HTTPException:
        raise
    except Exception as e:
        raise_if_database_unavailable(e)
        logger.error(f"Error querying anomalies: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to query anomalies"
        )


@router.get(
    "/{service_id}/count",
    summary="Count anomalies",
    description="Get count of anomaly results for a service"
)
def count_anomalies(
    service_id: UUID,
    start_time: AwareDatetime | None = Query(
        None, description="Start time (timezone-aware ISO 8601 format)"
    ),
    end_time: AwareDatetime | None = Query(
        None, description="End time (timezone-aware ISO 8601 format)"
    ),
    anomalies_only: bool = Query(True, description="Count only detected anomalies"),
    db: Session = Depends(get_database_session)
):
    """
    Count anomaly results.
    
    Returns the count of anomaly detection results with optional filtering.
    """
    try:
        service = AnomalyService(db)
        count = service.count_anomalies(
            service_id,
            start_time=start_time,
            end_time=end_time,
            anomalies_only=anomalies_only
        )
        
        return {
            "service_id": service_id,
            "count": count,
            "start_time": start_time,
            "end_time": end_time,
            "anomalies_only": anomalies_only
        }
        
    except ServiceNotFoundException as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )
    except HTTPException:
        raise
    except Exception as e:
        raise_if_database_unavailable(e)
        logger.error(f"Error counting anomalies: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to count anomalies"
        )


@router.get(
    "/detectors/info",
    summary="Get detector information",
    description="Get information about available anomaly detectors"
)
def get_detector_info(
    service_id: UUID | None = Query(
        None, description="Optionally inspect the model for one service"
    ),
    db: Session = Depends(get_database_session),
):
    """
    Get detector information.
    
    Returns information about available detectors including:
    - Rule-based detector status and thresholds
    - ML detector status and model info
    """
    try:
        service = AnomalyService(db)
        info = service.get_detector_info(
            service_id=str(service_id) if service_id is not None else None
        )
        return info
        
    except Exception as e:
        raise_if_database_unavailable(e)
        logger.error(f"Error getting detector info: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get detector information"
        )


@router.post(
    "/detectors/reload",
    summary="Reload ML detector",
    description="Reload the ML model from disk (useful after training)"
)
def reload_ml_detector(
    service_id: UUID | None = Query(
        None, description="Optionally reload the model for one service"
    ),
    db: Session = Depends(get_database_session),
):
    """
    Reload ML detector.
    
    Attempts to load the latest trained ML model from disk.
    Useful after training a new model.
    """
    try:
        service = AnomalyService(db)
        service_id_value = str(service_id) if service_id is not None else None
        success = service.reload_ml_model(service_id=service_id_value)
        
        if success:
            return {
                "status": "success",
                "message": "ML detector reloaded successfully",
                "detector_info": service.get_detector_info(service_id=service_id_value)
            }
        else:
            return {
                "status": "failed",
                "message": "Failed to reload ML detector - no trained model found"
            }
        
    except Exception as e:
        raise_if_database_unavailable(e)
        logger.error(f"Error reloading ML detector: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to reload ML detector"
        )
