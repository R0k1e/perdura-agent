"""Dashboard setup transport."""

from __future__ import annotations

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.setup import (
    DashboardSetupConfigView,
    DashboardSetupStatusView,
    ProviderTestRequest,
    ProviderTestResponse,
    SetupCompletionRequest,
    SetupCompletionView,
    SetupConfigPatch,
)

from ..deps import (
    ApplicationServicesDep,
    DashboardMutationContextDep,
    SetupServiceDep,
)

router = APIRouter(
    prefix="/ui-api/v1/setup",
    tags=["setup"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)


@router.get("/status", response_model=DashboardSetupStatusView)
async def setup_status(
    request: Request, service: SetupServiceDep
) -> DashboardSetupStatusView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(request, service.dashboard_status(context))


@router.get("/config", response_model=DashboardSetupConfigView)
async def setup_config(
    request: Request, service: SetupServiceDep
) -> DashboardSetupConfigView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(request, service.dashboard_config(context))


@router.post("/config", response_model=DashboardSetupConfigView)
async def setup_write_config(
    patch: SetupConfigPatch,
    request: Request,
    service: SetupServiceDep,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
) -> DashboardSetupConfigView:
    config = await invoke_application(
        request,
        service.dashboard_write_config(context, patch),
    )
    # The backend section derives the default model's account usage from it.
    services.channels.invalidate_backend()
    return config


@router.post("/complete", response_model=SetupCompletionView)
async def setup_complete(
    request: Request,
    service: SetupServiceDep,
    services: ApplicationServicesDep,
    context: DashboardMutationContextDep,
    completion: SetupCompletionRequest | None = None,
) -> SetupCompletionView:
    asked = SetupCompletionRequest() if completion is None else completion
    view = await invoke_application(
        request,
        service.dashboard_complete_setup(context, asked),
    )
    if asked.models is not None:
        # A connect saved models; the backend section derives account usage from them.
        services.channels.invalidate_backend()
    return view


@router.post("/provider/test", response_model=ProviderTestResponse)
async def setup_provider_test(
    request: ProviderTestRequest,
    http_request: Request,
    service: SetupServiceDep,
    context: DashboardMutationContextDep,
) -> ProviderTestResponse:
    return await invoke_application(
        http_request,
        service.dashboard_test_provider(context, request),
    )
