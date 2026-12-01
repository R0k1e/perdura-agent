"""Dashboard runtime diagnostics transport."""

from __future__ import annotations

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.instance_diagnostics import (
    DashboardModelPriceView,
    DashboardProviderModelsView,
)

router = APIRouter(
    prefix="/ui-api/v1/runtime",
    tags=["runtime"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)


@router.get("/provider-models", response_model=DashboardProviderModelsView)
async def read_runtime_provider_models_endpoint(
    request: Request,
    services: ApplicationServicesDep,
    provider: str,
    auth_file: str | None = None,
) -> DashboardProviderModelsView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.runtime_queries.dashboard_provider_models(
            context, provider, auth_file
        ),
    )


@router.get("/model-price", response_model=DashboardModelPriceView)
async def read_runtime_model_price_endpoint(
    request: Request,
    services: ApplicationServicesDep,
    provider: str,
    model_name: str,
) -> DashboardModelPriceView:
    context = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.runtime_queries.dashboard_model_price(context, provider, model_name),
    )


__all__ = ["router"]
