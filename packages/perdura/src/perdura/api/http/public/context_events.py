"""Public transport for Context-owned event rules and recorded firings."""

from fastapi import APIRouter, Query, Request
from perdura.abi.plugin.events import SubscriptionId
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import ApplicationServicesDep, PublicMutationContextDep
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.public.events.commands import EventCancellation
from perdura.contracts.public.events.views import (
    ContextEventListResponse,
    EventActivityListResponse,
    EventScheduleListResponse,
    UnreadableContextEventListResponse,
)
from perdura.primitive.identities import ContextId, MessageId

router = APIRouter(
    prefix="/api/v1/contexts/{context_id}/events",
    responses=APPLICATION_PROBLEM_RESPONSES,
)


@router.get("", response_model=ContextEventListResponse)
async def list_events(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> ContextEventListResponse:
    call = request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)
    rows = await invoke_application(
        request, services.events.list_events(call, ContextId(context_id))
    )
    return ContextEventListResponse.model_validate(
        [row.model_dump(mode="python") for row in rows]
    )


@router.get("/unreadable", response_model=UnreadableContextEventListResponse)
async def unreadable_events(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> UnreadableContextEventListResponse:
    """The subscriptions the list leaves out: their own stored row is damaged."""

    call = request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)
    rows = await invoke_application(
        request, services.events.list_unreadable_events(call, ContextId(context_id))
    )
    return UnreadableContextEventListResponse.model_validate(
        [row.model_dump(mode="python") for row in rows]
    )


@router.get("/activity", response_model=EventActivityListResponse)
async def event_activity(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    event_id: str | None = None,
    since: float | None = None,
    until: float | None = None,
    limit: int | None = Query(None, ge=1),
    before: MessageId | None = None,
) -> EventActivityListResponse:
    call = request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)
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
    return EventActivityListResponse.model_validate(
        [row.model_dump(mode="python") for row in rows]
    )


@router.get("/schedule", response_model=EventScheduleListResponse)
async def event_schedule(
    request: Request,
    context_id: str,
    services: ApplicationServicesDep,
    since: float,
    until: float,
) -> EventScheduleListResponse:
    call = request_call_context(request, source_plane=BoundarySourcePlane.PUBLIC)
    rows = await invoke_application(
        request,
        services.events.list_event_schedule(
            call, ContextId(context_id), since=since, until=until
        ),
    )
    return EventScheduleListResponse.model_validate(
        [row.model_dump(mode="python") for row in rows]
    )


@router.post("/{event_id}/cancel", response_model=EventCancellation)
async def cancel_event(
    request: Request,
    context_id: str,
    event_id: str,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> EventCancellation:
    return await invoke_application(
        request,
        services.events.cancel_event(
            call, ContextId(context_id), SubscriptionId(event_id)
        ),
    )
