"""Public native Context communication transport."""

from collections.abc import AsyncGenerator
from contextlib import aclosing

from fastapi import APIRouter, Query, Request
from perdura.abi.plugin.channel import ChannelMessageView as RecordedChannelMessageView
from perdura.api.http.boundary import (
    invoke_application,
    request_call_context,
    resumed_stream_cursor,
    serialize_channel_events,
)
from perdura.api.http.deps import ApplicationServicesDep, PublicMutationContextDep
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    sse_response_documentation,
)
from perdura.api.http.streaming import ServerSentEventResponse, event_stream_response
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.app.channel_use_cases import (
    addressable_channel_message_data,
    addressable_channel_message_meta,
)
from perdura.contracts.messaging.channels import ChannelEvent as RecordedChannelEvent
from perdura.contracts.public.channels.commands import (
    ChannelSeen,
    MarkChannelSeenRequest,
    MessageReceipt,
    MessageRequest,
)
from perdura.contracts.public.channels.views import (
    Channel,
    ChannelEvent,
    ChannelListResponse,
    ChannelMessagePage,
    ChannelMessageView,
    ChannelReplyThreadPage,
)
from perdura.primitive.identities import ChannelId, ContextId, EndpointId, MessageId
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter(
    prefix="/api/v1/contexts/{context_id}/channels",
    tags=["channels"],
    responses=APPLICATION_PROBLEM_RESPONSES,
)


def _message(view: RecordedChannelMessageView) -> ChannelMessageView:
    return ChannelMessageView(
        message_id=view.message_id,
        channel=view.channel,
        meta=addressable_channel_message_meta(view.meta),
        data=addressable_channel_message_data(view.data),
        attachments=view.attachments,
        created_at=view.created_at,
    )


async def _events(
    stream: AsyncGenerator[RecordedChannelEvent],
) -> AsyncGenerator[ChannelEvent]:
    async with aclosing(stream):
        async for event in stream:
            yield ChannelEvent(
                kind=event.kind,
                data=None if event.data is None else _message(event.data),
                cursor=event.cursor,
            )


class RenameChannelRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str = Field(min_length=1)


@router.get("", response_model=ChannelListResponse, operation_id="channels.list")
async def list_channels(
    request: Request, context_id: str, services: ApplicationServicesDep
) -> ChannelListResponse:
    channels = await invoke_application(
        request,
        services.channels.list_channels(
            ContextId(context_id),
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.PUBLIC
            ),
        ),
    )
    return ChannelListResponse(root=tuple(channels))


@router.get(
    "/{channel_id}/messages",
    response_model=ChannelMessagePage,
    operation_id="channels.messages",
)
async def list_messages(
    request: Request,
    context_id: str,
    channel_id: str,
    services: ApplicationServicesDep,
    limit: int = Query(200, ge=1, le=200),
    cursor: str | None = None,
    sender: str | None = None,
    kind: str | None = None,
) -> ChannelMessagePage:
    page = await invoke_application(
        request,
        services.channels.list_messages(
            ContextId(context_id),
            ChannelId(channel_id),
            limit=limit,
            cursor=None if cursor is None else MessageId(cursor),
            sender=None if sender is None else EndpointId(sender),
            kind=kind,
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.PUBLIC
            ),
        ),
    )
    return ChannelMessagePage(
        messages=[_message(message) for message in page.messages],
        has_more=page.has_more,
        next_cursor=page.next_cursor,
        stream_cursor=page.stream_cursor,
    )


@router.post(
    "/{channel_id}/messages",
    response_model=MessageReceipt,
    operation_id="channels.send",
)
async def send_message(
    request: Request,
    context_id: str,
    channel_id: str,
    body: MessageRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> MessageReceipt:
    return await invoke_application(
        request,
        services.channels.send_message(
            ContextId(context_id), ChannelId(channel_id), body, call_context=call
        ),
    )


@router.get(
    "/{channel_id}/reply-thread",
    response_model=ChannelReplyThreadPage,
    operation_id="channels.reply_thread",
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
    page = await invoke_application(
        request,
        services.channels.get_reply_thread(
            ContextId(context_id),
            ChannelId(channel_id),
            anchor=MessageId(anchor),
            limit=limit,
            cursor=None if cursor is None else MessageId(cursor),
            call_context=request_call_context(
                request, source_plane=BoundarySourcePlane.PUBLIC
            ),
        ),
    )
    return ChannelReplyThreadPage(
        root=_message(page.root),
        replies=[_message(message) for message in page.replies],
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )


@router.post(
    "/{channel_id}/rename", response_model=Channel, operation_id="channels.rename"
)
async def rename_channel(
    request: Request,
    context_id: str,
    channel_id: str,
    body: RenameChannelRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> Channel:
    return await invoke_application(
        request,
        services.channels.rename_channel(
            ContextId(context_id), ChannelId(channel_id), body.name, call_context=call
        ),
    )


@router.post(
    "/{channel_id}/seen", response_model=ChannelSeen, operation_id="channels.seen"
)
async def mark_seen(
    request: Request,
    context_id: str,
    channel_id: str,
    body: MarkChannelSeenRequest,
    services: ApplicationServicesDep,
    call: PublicMutationContextDep,
) -> ChannelSeen:
    return await invoke_application(
        request,
        services.channels.mark_channel_seen(
            ContextId(context_id), ChannelId(channel_id), body, call_context=call
        ),
    )


@router.get(
    "/{channel_id}/events",
    response_model=ChannelEvent,
    response_class=ServerSentEventResponse,
    responses=sse_response_documentation("ChannelEvent"),
    operation_id="channels.events",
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
                request, source_plane=BoundarySourcePlane.PUBLIC
            ),
        ),
    )
    return event_stream_response(serialize_channel_events(_events(stream)))
