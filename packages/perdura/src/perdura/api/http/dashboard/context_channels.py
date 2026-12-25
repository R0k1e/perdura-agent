"""Public native Context communication transport."""

from fastapi import APIRouter, Query, Request
from perdura.abi.plugin.channel import ChannelReplyThreadPage
from perdura.api.http.boundary import (
    invoke_application,
    request_call_context,
    resumed_stream_cursor,
    serialize_channel_events,
)
from perdura.api.http.deps import ApplicationServicesDep, DashboardMutationContextDep
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    sse_response_documentation,
)
from perdura.api.http.streaming import ServerSentEventResponse, event_stream_response
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.dashboard.channels import (
    DashboardChannel,
    DashboardChannelActivityPage,
    DashboardChannelListResponse,
    DashboardChannelSeen,
    DashboardMarkChannelSeenRequest,
)
from perdura.contracts.messaging.channels import ChannelEvent, ChannelMessagePage
from perdura.contracts.public.channels.commands import (
    MarkChannelSeenRequest,
    MessageReceipt,
    MessageRequest,
)
from perdura.primitive.identities import ChannelId, ContextId, MessageId
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter(
    prefix="/ui-api/v1/contexts/{context_id}/channels",
    tags=["channels"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)


class RenameChannelRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str = Field(min_length=1)


@router.get(
    "",
    response_model=DashboardChannelListResponse,
    operation_id="dashboard_channels.list",
)
async def list_channels(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> DashboardChannelListResponse:
    channels = await invoke_application(
        request,
        services.channels.list_channels(
            ContextId(context_id),
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.DASHBOARD
            ),
        ),
    )
    return DashboardChannelListResponse.model_validate(
        [channel.model_dump() for channel in channels]
    )


@router.get(
    "/{channel_id}/messages",
    response_model=ChannelMessagePage,
    operation_id="dashboard_channels.messages",
)
async def list_messages(
    request: Request,
    context_id: str,
    channel_id: str,
    services: ApplicationServicesDep,
    limit: int = Query(200, ge=1, le=200),
    cursor: str | None = None,
) -> ChannelMessagePage:
    return await invoke_application(
        request,
        services.channels.list_messages(
            ContextId(context_id),
            ChannelId(channel_id),
            limit=limit,
            cursor=None if cursor is None else MessageId(cursor),
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.DASHBOARD
            ),
        ),
    )


@router.get(
    "/{channel_id}/activity",
    response_model=DashboardChannelActivityPage,
    operation_id="dashboard_channels.activity",
)
async def list_activity(
    request: Request,
    context_id: str,
    channel_id: str,
    services: ApplicationServicesDep,
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = None,
) -> DashboardChannelActivityPage:
    return await invoke_application(
        request,
        services.channels.list_activity_page(
            ContextId(context_id),
            ChannelId(channel_id),
            limit=limit,
            cursor=cursor,
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.DASHBOARD
            ),
        ),
    )


@router.post(
    "/{channel_id}/messages",
    response_model=MessageReceipt,
    operation_id="dashboard_channels.send",
)
async def send_message(
    request: Request,
    context_id: str,
    channel_id: str,
    body: MessageRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> MessageReceipt:
    return await invoke_application(
        request,
        services.channels.send_message(
            ContextId(context_id),
            ChannelId(channel_id),
            body,
            call_context=call,
        ),
    )


@router.get(
    "/{channel_id}/reply-thread",
    response_model=ChannelReplyThreadPage,
    operation_id="dashboard_channels.reply_thread",
)
async def reply_thread(
    request: Request,
    context_id: str,
    channel_id: str,
    anchor: str,
    services: ApplicationServicesDep,
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = None,
) -> ChannelReplyThreadPage:
    return await invoke_application(
        request,
        services.channels.get_reply_thread(
            ContextId(context_id),
            ChannelId(channel_id),
            anchor=MessageId(anchor),
            limit=limit,
            cursor=None if cursor is None else MessageId(cursor),
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.DASHBOARD
            ),
        ),
    )


@router.post(
    "/{channel_id}/rename",
    response_model=DashboardChannel,
    operation_id="dashboard_channels.rename",
)
async def rename_channel(
    request: Request,
    context_id: str,
    channel_id: str,
    body: RenameChannelRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardChannel:
    view = await invoke_application(
        request,
        services.channels.rename_channel(
            ContextId(context_id), ChannelId(channel_id), body.name, call_context=call
        ),
    )
    return DashboardChannel.model_validate(view.model_dump())


@router.post(
    "/{channel_id}/seen",
    response_model=DashboardChannelSeen,
    operation_id="dashboard_channels.seen",
)
async def mark_seen(
    request: Request,
    context_id: str,
    channel_id: str,
    body: DashboardMarkChannelSeenRequest,
    services: ApplicationServicesDep,
    call: DashboardMutationContextDep,
) -> DashboardChannelSeen:
    view = await invoke_application(
        request,
        services.channels.mark_channel_seen(
            ContextId(context_id),
            ChannelId(channel_id),
            MarkChannelSeenRequest.model_validate(body.model_dump()),
            call_context=call,
        ),
    )
    return DashboardChannelSeen.model_validate(view.model_dump())


@router.get(
    "/{channel_id}/events",
    response_model=ChannelEvent,
    response_class=ServerSentEventResponse,
    responses=sse_response_documentation("ChannelEvent"),
    operation_id="dashboard_channels.events",
)
async def events(
    request: Request,
    context_id: str,
    channel_id: str,
    services: ApplicationServicesDep,
    after_cursor: str | None = None,
):
    stream = await invoke_application(
        request,
        services.channels.open_stream(
            ContextId(context_id),
            ChannelId(channel_id),
            after_cursor=resumed_stream_cursor(request, after_cursor=after_cursor),
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.DASHBOARD
            ),
        ),
    )
    return event_stream_response(serialize_channel_events(stream))
