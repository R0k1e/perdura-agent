from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi.testclient import TestClient
from perdura.abi.plugin.channel import (
    ChannelMessageMeta,
    ChannelMessageView,
    ChannelSenderIdentity,
    ChannelTextMessageData,
)
from perdura.abi.plugin.events import EventSubscriptionStatus, SubscriptionId
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.context_channels import router as channels_router
from perdura.api.http.public.context_events import router as events_router
from perdura.api.http.streaming import LiveStreamLifetime
from perdura.contracts.messaging.channels import (
    ChannelEvent,
    ChannelEventKind,
    ChannelMessagePage,
)
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.contracts.public.channels.commands import ChannelSeen, MessageReceipt
from perdura.contracts.public.channels.views import (
    Channel,
)
from perdura.contracts.public.events.commands import EventCancellation
from perdura.contracts.public.events.views import EventScheduleOccurrenceView
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    RunId,
)
from returns.result import Success

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")
_CHANNEL_ID = ChannelId("channel-1")


async def _stream() -> AsyncIterator[ChannelEvent]:
    message = ChannelMessageView(
        message_id=MessageId("message-1"),
        channel=_CHANNEL_ID,
        meta=ChannelMessageMeta(
            name="communication.message_posted",
            sender_endpoint_id="context:context-1",
            sender_name="Agent",
            sender_is_user=False,
            sender_identity=ChannelSenderIdentity(
                endpoint_id="context:context-1",
                endpoint_kind="context",
                display_name="Agent",
                avatar_label="AG",
                context_id=_CONTEXT_ID,
            ),
            origin=None,
        ),
        data=ChannelTextMessageData(text="ready"),
        inference_inbox_deliveries=[],
        created_at=1.0,
    )
    for kind in (ChannelEventKind.MESSAGE, ChannelEventKind.MESSAGE_UPDATED):
        yield ChannelEvent(kind=kind, data=message)


class _Channels:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ContextId, ChannelId | None]] = []

    async def send_message(self, context_id, channel_id, request, *, call_context):
        del request, call_context
        self.calls.append(("send_message", context_id, channel_id))
        return Success(MessageReceipt(message_id=MessageId("message-1")))

    async def list_channels(self, context_id, *, call_context):
        del call_context
        self.calls.append(("list_channels", context_id, None))
        return Success([])

    async def list_messages(self, context_id, channel_id, **filters):
        del filters
        self.calls.append(("list_messages", context_id, channel_id))
        return Success(
            ChannelMessagePage(
                messages=[],
                has_more=False,
                stream_cursor=MessageLogCursor("ml1.MA"),
            )
        )

    async def open_stream(
        self, context_id, channel_id, *, after_cursor=None, call_context
    ):
        del after_cursor, call_context
        self.calls.append(("open_stream", context_id, channel_id))
        return Success(_stream())

    async def mark_channel_seen(self, context_id, channel_id, request, *, call_context):
        del request, call_context
        self.calls.append(("mark_channel_seen", context_id, channel_id))
        return Success(
            ChannelSeen(
                channel_id=channel_id,
                last_seen_info_message_id=MessageId("message-1"),
            )
        )

    async def rename_channel(self, context_id, channel_id, name, *, call_context):
        del call_context
        self.calls.append(("rename_channel", context_id, channel_id))
        return Success(Channel(channel_id=channel_id, name=name, created_at=1.0))


class _Events:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ContextId]] = []

    async def list_events(self, call_context, context_id):
        del call_context
        self.calls.append(("list_events", context_id))
        return Success([])

    async def list_event_activity(
        self,
        call_context,
        context_id,
        *,
        event_id=None,
        since=None,
        until=None,
        limit=None,
        before=None,
    ):
        del call_context, event_id, since, until, limit, before
        self.calls.append(("list_event_activity", context_id))
        return Success([])

    async def list_event_schedule(self, call_context, context_id, *, since, until):
        del call_context
        self.calls.append(("list_event_schedule", context_id))
        assert since == 10.0
        assert until == 20.0
        return Success(
            [
                EventScheduleOccurrenceView(
                    event_id=SubscriptionId("event-1"),
                    owner_context_id=context_id,
                    scheduled_at=12.0,
                )
            ]
        )

    async def cancel_event(self, call_context, context_id, event_id):
        del call_context
        self.calls.append(("cancel_event", context_id))
        return Success(
            EventCancellation(
                status=EventSubscriptionStatus.CANCELLED,
                context_id=context_id,
                event_id=event_id,
            )
        )


class _Services:
    def __init__(self) -> None:
        self.events = _Events()
        self.channels = _Channels()


def _app(services: _Services) -> FastAPI:
    app = FastAPI()
    app.state.live_stream_lifetime = LiveStreamLifetime()
    app.include_router(channels_router)
    app.include_router(events_router)
    app.dependency_overrides[get_application_services] = lambda: services
    return app


def test_context_channel_and_event_routes_call_the_injected_services() -> None:
    services = _Services()
    headers = {
        "X-Request-ID": "request-context-channel",
        "Idempotency-Key": "context-channel-command",
    }
    context = f"/api/v1/contexts/{_CONTEXT_ID}"
    channels = f"{context}/channels"
    events = f"{context}/events"
    with TestClient(_app(services)) as client:
        assert client.get(channels, headers=headers).json() == []
        assert client.post(
            f"{channels}/{_CHANNEL_ID}/messages",
            json={"message": "hello"},
            headers=headers,
        ).json() == {"message_id": "message-1"}
        assert client.get(
            f"{channels}/{_CHANNEL_ID}/messages", headers=headers
        ).json() == {
            "messages": [],
            "has_more": False,
            "next_cursor": None,
            "stream_cursor": "ml1.MA",
        }
        stream = client.get(f"{channels}/{_CHANNEL_ID}/events", headers=headers)
        assert "event: message" in stream.text
        assert "event: message_updated" in stream.text
        assert client.post(
            f"{channels}/{_CHANNEL_ID}/seen",
            json={"through_message_id": "message-1"},
            headers=headers,
        ).json() == {
            "channel_id": "channel-1",
            "last_seen_info_message_id": "message-1",
        }
        renamed = client.post(
            f"{channels}/{_CHANNEL_ID}/rename",
            json={"name": "Renamed"},
            headers=headers,
        )
        assert renamed.status_code == 200
        assert renamed.json()["name"] == "Renamed"
        assert client.get(events, headers=headers).json() == []
        assert (
            client.get(f"{events}/activity?event_id=event-1", headers=headers).json()
            == []
        )
        assert client.get(
            f"{events}/schedule?since=10&until=20", headers=headers
        ).json() == [
            {
                "event_id": "event-1",
                "owner_context_id": "context-1",
                "scheduled_at": 12.0,
            }
        ]
        assert client.post(f"{events}/event-1/cancel", headers=headers).json() == {
            "status": "cancelled",
            "context_id": "context-1",
            "event_id": "event-1",
        }

    assert [name for name, _, _ in services.channels.calls] == [
        "list_channels",
        "send_message",
        "list_messages",
        "open_stream",
        "mark_channel_seen",
        "rename_channel",
    ]
    assert all(
        context_id == _CONTEXT_ID for _, context_id, _ in services.channels.calls
    )
    assert [name for name, _ in services.events.calls] == [
        "list_events",
        "list_event_activity",
        "list_event_schedule",
        "cancel_event",
    ]
    assert all(context_id == _CONTEXT_ID for _, context_id in services.events.calls)
