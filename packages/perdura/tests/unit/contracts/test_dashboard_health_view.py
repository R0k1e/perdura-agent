from __future__ import annotations

import pytest
from perdura.app.health import (
    DiagnosticCode,
    HealthItem,
    HealthReport,
    dashboard_health_report,
)
from perdura.contracts.dashboard.health import (
    DashboardHealthCheckRequest,
    DashboardHealthReportView,
)
from perdura.primitive.health import HealthProfile, HealthStatus
from perdura.primitive.identities import HealthCheckId
from pydantic import ValidationError


def _report(status: HealthStatus) -> HealthReport:
    return HealthReport(
        profile=HealthProfile.QUICK,
        status=status,
        items=(
            HealthItem(
                id=HealthCheckId("runtime"),
                title="Runtime",
                status=status,
                message="Runtime is not reachable.",
                guide="Start the local host and retry.",
                code=DiagnosticCode.RUNTIME_UNHEALTHY,
            ),
        ),
        started_at=0.0,
    )


@pytest.mark.parametrize("status", list(HealthStatus))
def test_projection_carries_status_without_string_erasure(status: HealthStatus) -> None:
    view = dashboard_health_report(_report(status))

    assert view.status is status
    assert view.profile is HealthProfile.QUICK
    assert view.items[0].status is status


def test_projection_preserves_item_explanation() -> None:
    view = dashboard_health_report(_report(HealthStatus.FAILED))

    item = view.items[0]
    assert item.title == "Runtime"
    assert item.message == "Runtime is not reachable."
    assert item.guide == "Start the local host and retry."
    assert item.code == DiagnosticCode.RUNTIME_UNHEALTHY.value


def test_serialized_report_uses_declared_enum_values() -> None:
    payload = dashboard_health_report(_report(HealthStatus.WARNING)).model_dump(
        mode="json"
    )

    assert payload["status"] == "warning"
    assert payload["profile"] == "quick"
    assert payload["items"][0]["status"] == "warning"


def test_report_view_rejects_unknown_status() -> None:
    with pytest.raises(ValidationError):
        DashboardHealthReportView(
            profile=HealthProfile.QUICK, status="degraded", items=()
        )


def test_check_request_defaults_to_quick_and_rejects_unknown_profile() -> None:
    assert DashboardHealthCheckRequest().profile is HealthProfile.QUICK

    with pytest.raises(ValidationError):
        DashboardHealthCheckRequest(profile="everything")
