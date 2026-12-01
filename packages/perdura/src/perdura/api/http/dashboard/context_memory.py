"""Dashboard reads of explicitly selected Context memory."""

from __future__ import annotations

from fastapi import APIRouter, Request
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.context_memory import (
    DashboardContextMemoryConceptView,
    DashboardContextMemoryView,
)
from perdura.primitive.identities import ContextId

router = APIRouter(prefix="/ui-api/v1", responses=APPLICATION_PROBLEM_RESPONSES)


@router.get("/contexts/{context_id}/memory", response_model=DashboardContextMemoryView)
async def get_context_memory(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
) -> DashboardContextMemoryView:
    return await invoke_application(
        request,
        services.memory.snapshot(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            ContextId(context_id),
        ),
    )


@router.get(
    "/contexts/{context_id}/memory/concepts/{path:path}",
    response_model=DashboardContextMemoryConceptView,
)
async def get_context_memory_concept(
    request: Request,
    context_id: str,
    path: str,
    services: ApplicationServicesDep,
) -> DashboardContextMemoryConceptView:
    return await invoke_application(
        request,
        services.memory.concept(
            request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD),
            ContextId(context_id),
            path,
        ),
    )
