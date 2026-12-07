"""Severity calculation for anomaly-triggered incidents."""

from typing import Any, Dict, Optional

from app.core.config import get_settings
from app.schemas.incident import IncidentSeverity


_SEVERITY_RANK = {
    IncidentSeverity.LOW: 0,
    IncidentSeverity.MEDIUM: 1,
    IncidentSeverity.HIGH: 2,
    IncidentSeverity.CRITICAL: 3,
}


def calculate_incident_severity(
    anomaly_score: Optional[float],
    detection_metadata: Optional[Dict[str, Any]] = None,
) -> IncidentSeverity:
    """Map a detector result to a severity without treating scores as probabilities.

    ML scores use the configured score boundaries. Rule-based results have no
    score, so their severity is based on how many configured rules fired.
    """
    settings = get_settings()

    if anomaly_score is not None:
        if anomaly_score >= settings.SEVERITY_CRITICAL_SCORE:
            return IncidentSeverity.CRITICAL
        if anomaly_score >= settings.SEVERITY_HIGH_SCORE:
            return IncidentSeverity.HIGH
        if anomaly_score >= settings.SEVERITY_MEDIUM_SCORE:
            return IncidentSeverity.MEDIUM
        return IncidentSeverity.LOW

    metadata = detection_metadata or {}
    triggered_rules = metadata.get("triggered_rules", [])
    fallback_count = len(triggered_rules) if isinstance(triggered_rules, list) else 0
    try:
        rule_count = int(metadata.get("rule_count", fallback_count))
    except (TypeError, ValueError):
        rule_count = fallback_count

    if rule_count >= 4:
        return IncidentSeverity.CRITICAL
    if rule_count == 3:
        return IncidentSeverity.HIGH
    if rule_count == 2:
        return IncidentSeverity.MEDIUM
    return IncidentSeverity.LOW


def more_severe(
    current: IncidentSeverity | str,
    candidate: IncidentSeverity,
) -> IncidentSeverity:
    """Keep an active incident's severity from decreasing as evidence arrives."""
    current_severity = (
        current if isinstance(current, IncidentSeverity) else IncidentSeverity(current)
    )
    if _SEVERITY_RANK[candidate] > _SEVERITY_RANK[current_severity]:
        return candidate
    return current_severity
