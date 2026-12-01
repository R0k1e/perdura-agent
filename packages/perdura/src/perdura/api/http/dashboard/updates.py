"""Dashboard product-update transport."""

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.app.update_models import ProductUpdateSummary
from perdura.contracts.update_surface import ProductSurfaceKind

router = APIRouter(prefix="/ui-api/v1", responses=APPLICATION_PROBLEM_RESPONSES)


@router.get("/product/update-summary", response_model=ProductUpdateSummary)
async def product_update_summary(
    request: Request,
    surface_kind: ProductSurfaceKind,
    services: ApplicationServicesDep,
) -> ProductUpdateSummary:
    return await invoke_application(
        request,
        services.updates.summary(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            surface_kind,
        ),
    )


__all__ = ["router"]
