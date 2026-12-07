import pytest

from app.schemas.incident import IncidentSeverity
from app.services.incident_severity import calculate_incident_severity


@pytest.mark.parametrize(
    ("score", "expected"),
    [
        (0.95, IncidentSeverity.CRITICAL),
        (0.80, IncidentSeverity.HIGH),
        (0.60, IncidentSeverity.MEDIUM),
        (0.20, IncidentSeverity.LOW),
    ],
)
def test_score_severity_uses_configured_thresholds(score, expected):
    assert calculate_incident_severity(score) == expected


@pytest.mark.parametrize(
    ("rule_count", "expected"),
    [
        (1, IncidentSeverity.LOW),
        (2, IncidentSeverity.MEDIUM),
        (3, IncidentSeverity.HIGH),
        (4, IncidentSeverity.CRITICAL),
    ],
)
def test_rule_severity_uses_number_of_triggered_rules(rule_count, expected):
    assert calculate_incident_severity(
        None,
        {"rule_count": rule_count},
    ) == expected
