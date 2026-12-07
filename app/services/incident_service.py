"""Incident creation, deduplication, querying, and lifecycle management."""

from datetime import datetime, timezone
from typing import List
from uuid import UUID

from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.core.exceptions import IncidentNotFoundException, ServiceNotFoundException
from app.core.logging import get_logger
from app.database.models.anomaly import AnomalyResult
from app.database.models.incident import Incident
from app.database.models.service import Service
from app.schemas.incident import (
    IncidentQueryParams,
    IncidentStatus,
    IncidentUpdate,
)
from app.services.incident_severity import calculate_incident_severity, more_severe

logger = get_logger(__name__)


class IncidentService:
    """Own incident persistence and lifecycle rules outside the API layer."""

    ACTIVE_STATUSES = (IncidentStatus.OPEN.value, IncidentStatus.INVESTIGATING.value)

    def __init__(self, db: Session):
        self.db = db

    def create_or_update_from_anomaly(
        self,
        anomaly: AnomalyResult,
        *,
        commit: bool = True,
    ) -> Incident:
        """Create one incident per service, or attach evidence to its active one.

        Locking the service row serializes concurrent anomaly events for that
        service on PostgreSQL, preventing two requests from both creating an
        initial active incident.
        """
        service = (
            self.db.query(Service)
            .filter(Service.id == anomaly.service_id)
            .with_for_update()
            .first()
        )
        if service is None:
            raise ServiceNotFoundException(str(anomaly.service_id))

        severity = calculate_incident_severity(
            anomaly.anomaly_score,
            anomaly.detection_metadata,
        )
        incident = (
            self.db.query(Incident)
            .filter(
                Incident.service_id == anomaly.service_id,
                Incident.status.in_(self.ACTIVE_STATUSES),
            )
            .order_by(desc(Incident.created_at))
            .first()
        )
        evidence = {
            "last_seen_at": anomaly.timestamp.isoformat(),
            "latest_anomaly_id": anomaly.id,
            "latest_detection_metadata": anomaly.detection_metadata or {},
        }

        if incident is None:
            incident = Incident(
                service_id=anomaly.service_id,
                status=IncidentStatus.OPEN.value,
                severity=severity.value,
                anomaly_score=anomaly.anomaly_score,
                detection_model=anomaly.model_name,
                meta={
                    "anomaly_count": 1,
                    "first_seen_at": anomaly.timestamp.isoformat(),
                    **evidence,
                },
            )
            self.db.add(incident)
            action = "created"
        else:
            metadata = dict(incident.meta or {})
            try:
                anomaly_count = max(1, int(metadata.get("anomaly_count", 1)))
            except (TypeError, ValueError):
                anomaly_count = 1
            metadata.update(evidence)
            metadata["anomaly_count"] = anomaly_count + 1

            incident.meta = metadata
            incident.severity = more_severe(incident.severity, severity).value
            if anomaly.anomaly_score is not None:
                incident.anomaly_score = anomaly.anomaly_score
            incident.detection_model = anomaly.model_name
            action = "updated"

        try:
            if commit:
                self.db.commit()
                self.db.refresh(incident)
            else:
                self.db.flush()
        except Exception:
            self.db.rollback()
            raise

        logger.info(
            "Incident %s for service %s (incident_id=%s)",
            action,
            anomaly.service_id,
            incident.id,
        )
        return incident

    def list_incidents(self, params: IncidentQueryParams) -> List[Incident]:
        query = self.db.query(Incident)

        if params.service_id is not None:
            query = query.filter(Incident.service_id == params.service_id)
        if params.status is not None:
            query = query.filter(Incident.status == params.status.value)
        if params.severity is not None:
            query = query.filter(Incident.severity == params.severity.value)

        return (
            query.order_by(desc(Incident.created_at))
            .offset(params.offset)
            .limit(params.limit)
            .all()
        )

    def get_incident_by_id(self, incident_id: UUID) -> Incident:
        incident = self.db.query(Incident).filter(Incident.id == incident_id).first()
        if incident is None:
            raise IncidentNotFoundException(str(incident_id))
        return incident

    def update_incident(
        self,
        incident_id: UUID,
        incident_update: IncidentUpdate,
    ) -> Incident:
        incident = self.get_incident_by_id(incident_id)
        updates = incident_update.model_dump(exclude_unset=True)

        requested_status = updates.get("status")
        if requested_status is not None:
            new_status = requested_status.value
            if new_status == IncidentStatus.RESOLVED.value:
                if incident.status != IncidentStatus.RESOLVED.value or incident.resolved_at is None:
                    incident.resolved_at = datetime.now(timezone.utc)
            else:
                incident.resolved_at = None
            incident.status = new_status

        requested_severity = updates.get("severity")
        if requested_severity is not None:
            incident.severity = requested_severity.value

        requested_meta = updates.get("meta")
        if requested_meta is not None:
            incident.meta = requested_meta

        try:
            self.db.commit()
            self.db.refresh(incident)
        except Exception:
            self.db.rollback()
            raise
        return incident
