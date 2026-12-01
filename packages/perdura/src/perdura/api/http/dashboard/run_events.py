"""Dashboard canonical Run execution stream with its own DTO."""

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
from perdura.contracts.dashboard.runs import DashboardRunExecutionEvent
from perdura.contracts.execution_events import RunExecutionEvent
from perdura.primitive.identities import ContextId, RunId

router = APIRouter(
    responses=APPLICATION_PROBLEM_RESPONSES,
    prefix="/ui-api/v1/contexts/{context_id}/runs/{run_id}",
    tags=["runs"],
)


async def serialize_run_events(
    stream: AsyncGenerator[RunExecutionEvent],
) -> AsyncIterator[str]:
    async with aclosing(stream):
        async for event in stream:
            view = DashboardRunExecutionEvent.model_validate(
                event.model_dump(mode="json")
            )
            yield sse_event(
                view.kind.value, view.model_dump(mode="json"), event_id=str(view.cursor)
            )


@router.get(
    "/execution/events",
    response_model=DashboardRunExecutionEvent,
    response_class=ServerSentEventResponse,
    responses=sse_response_documentation("DashboardRunExecutionEvent"),
    operation_id="dashboard_runs.execution_events",
)
async def events(
    request: Request,
    context_id: str,
    run_id: str,
    services: ApplicationServicesDep,
    after_cursor: str | None = None,
):
    stream = await invoke_application(
        request,
        services.channels.open_run_stream(
            ContextId(context_id),
            RunId(run_id),
            after_cursor=resumed_stream_cursor(request, after_cursor),
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.DASHBOARD
            ),
        ),
    )
    return event_stream_response(serialize_run_events(stream))
