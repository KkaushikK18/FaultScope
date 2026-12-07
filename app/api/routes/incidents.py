"""Incident query and lifecycle API routes."""

from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_database_session, raise_if_database_unavailable
from app.core.exceptions import IncidentNotFoundException
from app.core.logging import get_logger
from app.schemas.incident import (
    IncidentQueryParams,
    IncidentResponse,
    IncidentSeverity,
    IncidentStatus,
    IncidentUpdate,
)
from app.services.incident_service import IncidentService

logger = get_logger(__name__)

router = APIRouter(prefix="/incidents", tags=["incidents"])


@router.get(
    "/",
    response_model=List[IncidentResponse],
    summary="List incidents",
    description="List incidents with optional service, status, and severity filters",
)
def list_incidents(
    service_id: Optional[UUID] = Query(None, description="Filter by service UUID"),
    incident_status: Optional[IncidentStatus] = Query(
        None, alias="status", description="Filter by incident status"
    ),
    severity: Optional[IncidentSeverity] = Query(None, description="Filter by severity"),
    limit: int = Query(50, ge=1, le=500, description="Maximum incidents to return"),
    offset: int = Query(0, ge=0, description="Number of incidents to skip"),
    db: Session = Depends(get_database_session),
):
    params = IncidentQueryParams(
        service_id=service_id,
        status=incident_status,
        severity=severity,
        limit=limit,
        offset=offset,
    )
    try:
        return IncidentService(db).list_incidents(params)
    except Exception as e:
        raise_if_database_unavailable(e)
        logger.error("Error listing incidents: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve incidents",
        ) from e


@router.get(
    "/{incident_id}",
    response_model=IncidentResponse,
    summary="Get incident",
    description="Retrieve an incident by UUID",
)
def get_incident(
    incident_id: UUID,
    db: Session = Depends(get_database_session),
):
    try:
        return IncidentService(db).get_incident_by_id(incident_id)
    except IncidentNotFoundException as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except Exception as e:
        raise_if_database_unavailable(e)
        logger.error("Error retrieving incident %s: %s", incident_id, e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve incident",
        ) from e


@router.patch(
    "/{incident_id}",
    response_model=IncidentResponse,
    summary="Update incident",
    description="Update an incident's status, severity, or metadata",
)
def update_incident(
    incident_id: UUID,
    incident_update: IncidentUpdate,
    db: Session = Depends(get_database_session),
):
    try:
        return IncidentService(db).update_incident(incident_id, incident_update)
    except IncidentNotFoundException as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except Exception as e:
        raise_if_database_unavailable(e)
        logger.error("Error updating incident %s: %s", incident_id, e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update incident",
        ) from e
