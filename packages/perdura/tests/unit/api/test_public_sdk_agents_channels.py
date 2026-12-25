from __future__ import annotations

import json
from collections.abc import AsyncGenerator

import httpx
from perdura.api.http.boundary import serialize_channel_events
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.contracts.public.channels import views
from perdura.sdk import (
    Channel,
    ChannelEventKind,
    ChannelId,
    ChannelListResponse,
    ChannelMessagePage,
    ChannelMessageView,
    ChannelSeen,
    Client,
    ContextEventListResponse,
    ContextId,
    EventActivityListResponse,
    EventCancellation,
    EventScheduleListResponse,
    EventSubscriptionStatus,
    IdempotencyKey,
    MarkChannelSeenRequest,
    MessageReceipt,
    MessageRequest,
    RenameChannelRequest,
)
from returns.result import Success

_MESSAGE_PAYLOAD = {
    "message_id": "message-1",
    "channel": "channel-1",
    "meta": {
        "name": "communication.message_posted",
        "origin": None,
        "sender_endpoint_id": "context:ctx-1",
        "sender_name": "Agent",
        "sender_is_user": False,
        "sender_identity": {
            "endpoint_id": "context:ctx-1",
            "endpoint_kind": "context",
            "context_id": "ctx-1",
            "display_name": "Agent",
            "avatar_label": "AG",
        },
    },
    "data": {"kind": "text", "text": "ready"},
    "created_at": 1.0,
}
_UPDATED_MESSAGE_PAYLOAD = dict(_MESSAGE_PAYLOAD)


async def test_operation_path_parameters_are_encoded_as_single_segments() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[])

    async with Client.connect(
        "http://sdk.example", transport=httpx.MockTransport(handler)
    ) as client:
        assert await client.events.list_event_activity(
            ContextId("ctx/1"), event_id="event?#", limit=20, before="last&seen"
        ) == Success(EventActivityListResponse(root=[]))
    assert (
        requests[0].url.raw_path.split(b"?")[0]
        == b"/api/v1/contexts/ctx%2F1/events/activity"
    )
    assert dict(requests[0].url.params) == {
        "event_id": "event?#",
        "limit": "20",
        "before": "last&seen",
    }


async def test_event_schedule_query_uses_the_half_open_window() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[])

    async with Client.connect(
        "http://sdk.example", transport=httpx.MockTransport(handler)
    ) as client:
        assert await client.events.list_event_schedule(
            ContextId("ctx-1"), since=10.0, until=20.0
        ) == Success(EventScheduleListResponse(root=[]))
    assert requests[0].url.path == "/api/v1/contexts/ctx-1/events/schedule"
    assert dict(requests[0].url.params) == {"since": "10.0", "until": "20.0"}


async def test_a_quiet_channel_stream_delivers_its_next_message() -> None:
    """The keepalives come from the serializer the Host answers with."""

    message = views.ChannelMessageView.model_validate(_MESSAGE_PAYLOAD)

    async def channel() -> AsyncGenerator[views.ChannelEvent]:
        keepalive = views.ChannelEvent(kind=views.ChannelEventKind.KEEPALIVE)
        yield keepalive
        for cursor in ("cursor-1", "cursor-2"):
            yield views.ChannelEvent(
                kind=views.ChannelEventKind.MESSAGE,
                data=message,
                cursor=MessageLogCursor(cursor),
            )
            yield keepalive
            yield keepalive

    async def handler(_request: httpx.Request) -> httpx.Response:
        body = "".join([frame async for frame in serialize_channel_events(channel())])
        return httpx.Response(
            200, text=body, headers={"Content-Type": "text/event-stream"}
        )

    async with Client.connect(
        "http://sdk.example", transport=httpx.MockTransport(handler)
    ) as client:
        opened = await client.channels.open_stream(
            ContextId("ctx-1"), ChannelId("channel-1")
        )
        received = [event async for event in opened.unwrap()]

    assert [(event.kind, event.cursor) for event in received] == [
        (ChannelEventKind.MESSAGE, "cursor-1"),
        (ChannelEventKind.MESSAGE, "cursor-2"),
    ]


async def test_connected_channel_and_event_capabilities_use_canonical_routes() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path.endswith("/channels/channel-1/events"):
            payload = "".join(
                f"id: cursor-{index}\nevent: {kind}\ndata: {json.dumps(value)}\n\n"
                for index, (kind, value) in enumerate(
                    [
                        ("message", _MESSAGE_PAYLOAD),
                        ("message_updated", _UPDATED_MESSAGE_PAYLOAD),
                    ]
                )
            )
            return httpx.Response(
                200, text=payload, headers={"Content-Type": "text/event-stream"}
            )
        if path.endswith("/seen"):
            return httpx.Response(
                200,
                json={
                    "channel_id": "channel-1",
                    "last_seen_info_message_id": "message-1",
                },
            )
        if path.endswith("/rename"):
            return httpx.Response(
                200,
                json={"channel_id": "channel-1", "name": "Renamed", "created_at": 1.0},
            )
        if path.endswith("/messages"):
            return httpx.Response(
                200,
                json={"message_id": "message-1"}
                if request.method == "POST"
                else {
                    "messages": [],
                    "has_more": False,
                    "next_cursor": None,
                    "stream_cursor": "message-cursor",
                },
            )
        if path.endswith("/reply-thread"):
            return httpx.Response(
                200,
                json={
                    "root": _MESSAGE_PAYLOAD,
                    "replies": [],
                    "has_more": False,
                    "next_cursor": None,
                },
            )
        if path.endswith("/cancel"):
            return httpx.Response(
                200,
                json={
                    "status": "cancelled",
                    "context_id": "ctx-1",
                    "event_id": "event-1",
                },
            )
        return httpx.Response(200, json=[])

    async with Client.connect(
        "http://sdk.example", transport=httpx.MockTransport(handler)
    ) as client:
        ctx, channel = ContextId("ctx-1"), ChannelId("channel-1")
        assert await client.channels.send_message(
            ctx,
            channel,
            MessageRequest(message="hello"),
            idempotency_key=IdempotencyKey("send-1"),
        ) == Success(MessageReceipt(message_id="message-1"))
        assert await client.channels.list_messages(ctx, channel) == Success(
            ChannelMessagePage(
                messages=[],
                has_more=False,
                next_cursor=None,
                stream_cursor="message-cursor",
            )
        )
        stream = (await client.channels.open_stream(ctx, channel)).unwrap()
        for kind, payload in [
            (ChannelEventKind.MESSAGE, _MESSAGE_PAYLOAD),
            (ChannelEventKind.MESSAGE_UPDATED, _UPDATED_MESSAGE_PAYLOAD),
        ]:
            event = await anext(stream)
            assert event.kind is kind
            assert event.data == ChannelMessageView.model_validate(payload)
        await stream.aclose()
        assert await client.channels.mark_channel_seen(
            ctx,
            channel,
            MarkChannelSeenRequest(through_message_id="message-1"),
            idempotency_key=IdempotencyKey("seen-1"),
        ) == Success(
            ChannelSeen(channel_id="channel-1", last_seen_info_message_id="message-1")
        )
        assert await client.channels.list_channels(ctx) == Success(
            ChannelListResponse(root=[])
        )
        assert await client.channels.rename_channel(
            ctx,
            channel,
            RenameChannelRequest(name="Renamed"),
            idempotency_key=IdempotencyKey("rename-1"),
        ) == Success(Channel(channel_id="channel-1", name="Renamed", created_at=1.0))
        thread = (
            await client.channels.get_reply_thread(
                ctx, channel, anchor="message-1", limit=3, cursor="reply-before"
            )
        ).unwrap()
        assert thread.root == ChannelMessageView.model_validate(_MESSAGE_PAYLOAD)
        assert thread.replies == []
        assert await client.events.list_events(ctx) == Success(
            ContextEventListResponse(root=[])
        )
        assert await client.events.list_event_activity(
            ctx, event_id="event-1"
        ) == Success(EventActivityListResponse(root=[]))
        assert await client.events.cancel_event(
            ctx, "event-1", idempotency_key=IdempotencyKey("cancel-event-1")
        ) == Success(
            EventCancellation(
                status=EventSubscriptionStatus.CANCELLED,
                context_id="ctx-1",
                event_id="event-1",
            )
        )
    assert len(requests) == 10
    assert all(request.headers["X-Request-ID"] for request in requests)
    mutations = {
        request.url.path: request.headers.get("Idempotency-Key")
        for request in requests
        if request.method == "POST"
    }
    assert mutations == {
        "/api/v1/contexts/ctx-1/channels/channel-1/messages": "send-1",
        "/api/v1/contexts/ctx-1/channels/channel-1/seen": "seen-1",
        "/api/v1/contexts/ctx-1/channels/channel-1/rename": "rename-1",
        "/api/v1/contexts/ctx-1/events/event-1/cancel": "cancel-event-1",
    }
    thread_request = next(
        request for request in requests if request.url.path.endswith("/reply-thread")
    )
    assert dict(thread_request.url.params) == {
        "anchor": "message-1",
        "limit": "3",
        "cursor": "reply-before",
    }
