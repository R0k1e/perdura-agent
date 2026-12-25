"""Dashboard transport for Context-owned event rules and recorded firings."""

from fastapi import APIRouter, Query, Request
from perdura.abi.plugin.events import SubscriptionId
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.context_events import (
    DashboardContextEventListResponse,
    DashboardEventActivityListResponse,
    DashboardEventCancellation,
    DashboardEventResumption,
    DashboardEventScheduleListResponse,
)
from perdura.primitive.identities import ContextId, MessageId

router = APIRouter(
    prefix="/ui-api/v1/contexts/{context_id}/events",
    responses=APPLICATION_PROBLEM_RESPONSES,
)


@router.get("", response_model=DashboardContextEventListResponse)
async def list_events(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> DashboardContextEventListResponse:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    rows = await invoke_application(
        request, services.events.list_events(call, ContextId(context_id))
    )
    return DashboardContextEventListResponse.model_validate(
        [row.model_dump(mode="python") for row in rows]
    )


@router.get("/activity", response_model=DashboardEventActivityListResponse)
async def event_activity(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    event_id: str | None = None,
    since: float | None = None,
    until: float | None = None,
    limit: int | None = Query(None, ge=1),
    before: MessageId | None = None,
) -> DashboardEventActivityListResponse:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    rows = await invoke_application(
        request,
        services.events.list_event_activity(
            call,
            ContextId(context_id),
            event_id=event_id,
            since=since,
            until=until,
            limit=limit,
            before=before,
        ),
    )
    return DashboardEventActivityListResponse.model_validate(
        [row.model_dump(mode="python") for row in rows]
    )


@router.get("/schedule", response_model=DashboardEventScheduleListResponse)
async def event_schedule(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    since: float,
    until: float,
) -> DashboardEventScheduleListResponse:
    call = request_call_context(request, source_plane=BoundarySourcePlane.DASHBOARD)
    rows = await invoke_application(
        request,
        services.events.list_event_schedule(
            call, ContextId(context_id), since=since, until=until
        ),
    )
    return DashboardEventScheduleListResponse.model_validate(
        [row.model_dump(mode="python") for row in rows]
    )


@router.post("/{event_id}/cancel", response_model=DashboardEventCancellation)
async def cancel_event(
    request: Request,
    context_id: str,
    event_id: str,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardEventCancellation:
    result = await invoke_application(
        request,
        services.events.cancel_event(
            call, ContextId(context_id), SubscriptionId(event_id)
        ),
    )
    return DashboardEventCancellation.model_validate(result.model_dump(mode="python"))


@router.post("/{event_id}/resume", response_model=DashboardEventResumption)
async def resume_event(
    request: Request,
    context_id: str,
    event_id: str,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardEventResumption:
    result = await invoke_application(
        request,
        services.events.resume_event(
            call, ContextId(context_id), SubscriptionId(event_id)
        ),
    )
    return DashboardEventResumption.model_validate(result.model_dump(mode="python"))
