from __future__ import annotations

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.health import (
    DashboardHealthCheckRequest,
    DashboardHealthReportView,
)

from ..deps import HealthServiceDep

router = APIRouter(
    prefix="/ui-api/v1/health",
    tags=["health"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)


@router.get("", response_model=DashboardHealthReportView)
async def latest_health(
    request: Request,
    health_service: HealthServiceDep,
) -> DashboardHealthReportView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        health_service.dashboard_latest(context),
    )


@router.post("/check", response_model=DashboardHealthReportView)
async def check_health(
    request: DashboardHealthCheckRequest,
    http_request: Request,
    health_service: HealthServiceDep,
) -> DashboardHealthReportView:
    context = request_call_context(
        http_request,
        source_plane=BoundarySourcePlane.DASHBOARD,
    )
    return await invoke_application(
        http_request,
        health_service.dashboard_check(context, request.profile),
    )


__all__ = ["router"]
