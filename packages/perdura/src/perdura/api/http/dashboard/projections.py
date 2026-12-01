"""Native Dashboard projection invalidations with explicit reconnect semantics."""

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing

from fastapi import APIRouter, Request
from perdura.api.http.boundary import (
    invoke_application,
    request_call_context,
    resumed_stream_cursor,
)
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    sse_response_documentation,
)
from perdura.api.http.streaming import (
    ServerSentEventResponse,
    event_stream_response,
    sse_event,
)
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.projection import DashboardProjectionEvent
from perdura.primitive.identities import ContextId

router = APIRouter(
    prefix="/ui-api/v1", tags=["projections"], responses=APPLICATION_PROBLEM_RESPONSES
)


async def serialize_projection_events(
    stream: AsyncGenerator[DashboardProjectionEvent],
) -> AsyncIterator[str]:
    async with aclosing(stream):
        async for event in stream:
            yield sse_event(
                event.kind.value,
                event.model_dump(mode="json"),
                event_id=None if event.cursor is None else str(event.cursor),
            )


@router.get(
    "/projections/events",
    response_model=DashboardProjectionEvent,
    response_class=ServerSentEventResponse,
    responses=sse_response_documentation("DashboardProjectionEvent"),
    operation_id="dashboard_projections.events",
)
async def events(
    request: Request, services: ApplicationServicesDep, after_cursor: str | None = None
):
    stream = await invoke_application(
        request,
        services.channels.open_projection_stream(
            context_id=None,
            after_cursor=resumed_stream_cursor(request, after_cursor),
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.DASHBOARD
            ),
        ),
    )
    return event_stream_response(serialize_projection_events(stream))


@router.get(
    "/contexts/{context_id}/projections/events",
    response_model=DashboardProjectionEvent,
    response_class=ServerSentEventResponse,
    responses=sse_response_documentation("DashboardProjectionEvent"),
    operation_id="dashboard_projections.context_events",
)
async def context_events(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    after_cursor: str | None = None,
):
    stream = await invoke_application(
        request,
        services.channels.open_projection_stream(
            context_id=ContextId(context_id),
            after_cursor=resumed_stream_cursor(request, after_cursor),
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.DASHBOARD
            ),
        ),
    )
    return event_stream_response(serialize_projection_events(stream))
