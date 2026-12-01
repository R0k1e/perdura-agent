"""Dashboard search returns what the person can open, grouped by kind."""

from fastapi import APIRouter, Query, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.search import DashboardSearchView

router = APIRouter(prefix="/ui-api/v1", responses=APPLICATION_PROBLEM_RESPONSES)


@router.get("/search", response_model=DashboardSearchView)
async def search(
    request: Request,
    services: ApplicationServicesDep,
    q: str = Query(min_length=1),
    limit: int = Query(50, ge=1),
) -> DashboardSearchView:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    return await invoke_application(
        request,
        services.search.search(call, q, limit=limit),
    )
