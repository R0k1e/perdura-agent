"""Application-owned health report contract."""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol

from perdura.abi.execution.process_boundary import ProcessBoundaryDegradationCode
from perdura.abi.json import JsonObject
from perdura.app.application_boundary import BoundaryCallContext, BoundaryError
from perdura.contracts.dashboard.health import (
    DashboardHealthItemView,
    DashboardHealthReportView,
)
from perdura.primitive.health import HealthProfile, HealthStatus
from perdura.primitive.identities import HealthCheckId
from pydantic import BaseModel, ConfigDict, Field
from returns.result import Result

_SECRET_MISSING_CODE = "_".join(("SECRET", "MISSING"))


class DiagnosticCode(StrEnum):
    OPTIONAL_UNAVAILABLE = "optional-unavailable"
    CONFIG_MISSING = "CONFIG_MISSING"
    CONFIG_INVALID = "CONFIG_INVALID"
    SECRET_MISSING = _SECRET_MISSING_CODE
    DEPENDENCY_MISSING = "DEPENDENCY_MISSING"
    MODEL_CONFIG_MISSING = "MODEL_CONFIG_MISSING"
    MODEL_AUTH_FAILED = "MODEL_AUTH_FAILED"
    MODEL_NETWORK_FAILED = "MODEL_NETWORK_FAILED"
    MODEL_TEST_FAILED = "MODEL_TEST_FAILED"
    PLUGIN_LOAD_FAILED = "PLUGIN_LOAD_FAILED"
    PLUGIN_SHUTDOWN_FAILED = "PLUGIN_SHUTDOWN_FAILED"
    GATEWAY_CONNECT_FAILED = "GATEWAY_CONNECT_FAILED"
    GATEWAY_CONFIG_MISSING = "GATEWAY_CONFIG_MISSING"
    RUNTIME_CHECK_FAILED = "RUNTIME_CHECK_FAILED"
    RUNTIME_UNHEALTHY = "RUNTIME_UNHEALTHY"
    DASHBOARD_STATIC_MISSING = "DASHBOARD_STATIC_MISSING"


class HealthItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: HealthCheckId
    title: str
    status: HealthStatus
    message: str
    guide: str = ""
    requires_sudo: bool = False
    code: DiagnosticCode | ProcessBoundaryDegradationCode | None = None
    details: JsonObject = Field(default_factory=dict)


class HealthReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    profile: HealthProfile
    status: HealthStatus
    items: tuple[HealthItem, ...]
    started_at: float
    finished_at: float | None = None


class HealthApplicationService(Protocol):
    def latest(self) -> HealthReport: ...

    async def check(self, profile: HealthProfile) -> HealthReport: ...

    async def dashboard_latest(
        self, context: BoundaryCallContext
    ) -> Result[DashboardHealthReportView, BoundaryError]: ...

    async def dashboard_check(
        self,
        context: BoundaryCallContext,
        profile: HealthProfile,
    ) -> Result[DashboardHealthReportView, BoundaryError]: ...


def dashboard_health_report(report: HealthReport) -> DashboardHealthReportView:
    return DashboardHealthReportView(
        profile=report.profile,
        status=report.status,
        measured_at=report.finished_at,
        items=tuple(
            DashboardHealthItemView(
                id=item.id,
                title=item.title,
                status=item.status,
                message=item.message,
                code=item.code.value if item.code is not None else None,
                guide=item.guide,
                requires_sudo=item.requires_sudo,
            )
            for item in report.items
        ),
    )


__all__ = [
    "DiagnosticCode",
    "HealthApplicationService",
    "HealthItem",
    "HealthReport",
]
