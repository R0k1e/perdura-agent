"""Behavior contracts for Context-owned Event subscriptions and scheduling."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import CONVERSATION_ROWS
from helpers.event_rows import EVENT_COMMANDS
from helpers.held_contexts import HeldContext
from helpers.row_commands import commit
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    RECORD_EXTERNAL_EVENT_FIRE,
    REGISTER_EVENT_SUBSCRIPTION,
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    FireEventTimer,
    FireOrdinal,
    RecordExternalEventFire,
    RegisterEventSubscription,
    RuntimeEventSourceSpec,
    SubscriptionId,
    TimerEventSource,
    TimerEverySource,
    WebhookEventSource,
    WebhookEventValue,
)
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.channel_use_cases import ChannelUseCases
from perdura.contracts.messaging.channels import ChannelEvent, ChannelEventKind
from perdura.contracts.messaging.cursor import (
    decode_message_log_checkpoint,
    encode_message_log_cursor,
)
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    ChannelProjection,
    EndpointProjection,
)
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.message_rows import post_message
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.events.commands import derive_event_schedule_id
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_REGISTERED,
)
from perdura.kernel.context.events.models import EventFired, EventSubscriptionRecord
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INPUT, SCHEDULE, SUBSCRIPTION
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.plugins.builtin.events.events import (
    EventSubscriptionHandle,
    FileWatchSourceTool,
    SubscribeTool,
    TimerAfterSourceTool,
    TimerAtSourceTool,
    TimerCronSourceTool,
    TimerEverySourceTool,
    WebhookSourceTool,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RequestId,
    ResourceId,
    RuntimeComponentId,
    ScheduleId,
    SchemaVersion,
)
from pydantic import ValidationError

_OWNER_CONTEXT = CONTEXT
_SUBSCRIPTION = SubscriptionId("subscription-events-1")
_REGISTERED_AT = OccurredAt(datetime(2026, 1, 1, tzinfo=UTC).timestamp())


class _RecordingSandboxCtx:
    def __init__(self, subscription_id: str) -> None:
        self._subscription_id = subscription_id
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def sys_call(self, name: str, arguments: dict[str, object]) -> object:
        self.calls.append((name, dict(arguments)))
        return {"subscription_id": self._subscription_id}


def _subscription(
    source: RuntimeEventSourceSpec, action: EventFunctionAction | None = None
) -> EventSubscription:
    return EventSubscription(
        filesystem_source=None,
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=_SUBSCRIPTION,
        owner_context_id=_OWNER_CONTEXT,
        source=source,
        action=action,
    )


def _context_record() -> ContextRecord:
    return ContextRecord(
        context_id=_OWNER_CONTEXT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Event owner",
        instructions="Own the Event subscription",
        opened_message_id=MessageId("opened"),
    )


def _conversation_rows(
    channels: tuple[tuple[str, ChannelId], ...],
) -> tuple[EndpointProjection | ChannelProjection | ChannelMembership, ...]:
    """The owner and its operator, both members of every named Channel."""

    context_endpoint = context_endpoint_id(_OWNER_CONTEXT)
    dashboard_endpoint = dashboard_endpoint_id(_OWNER_CONTEXT)
    endpoints = (
        CommunicationEndpoint(
            endpoint_id=context_endpoint,
            descriptor=ContextEndpointDescriptor(
                kind=EndpointKind.CONTEXT,
                context_id=_OWNER_CONTEXT,
                display_name="Owner",
                role="Research",
                driver=LlmDriverSpec(description="Owns this Context."),
            ),
        ),
        CommunicationEndpoint(
            endpoint_id=dashboard_endpoint,
            descriptor=ImEndpointDescriptor(
                kind=EndpointKind.IM,
                platform="dashboard",
                connection="default",
                session=str(_OWNER_CONTEXT),
                name="Operator",
                owner_context_id=_OWNER_CONTEXT,
                profile_id=None,
                profile_owner=None,
            ),
        ),
    )
    rows: list[EndpointProjection | ChannelProjection | ChannelMembership] = [
        EndpointProjection(endpoint=endpoint, registered_at=OccurredAt(1.0))
        for endpoint in endpoints
    ]
    for index, (label, channel_id) in enumerate(channels):
        rows.append(
            ChannelProjection(
                definition=ChannelDefinition(
                    channel_id=channel_id, name=ChannelName(label)
                ),
                created_at=OccurredAt(float(index + 3)),
            )
        )
        rows.extend(
            ChannelMembership(channel_id=channel_id, endpoint_id=member)
            for member in (context_endpoint, dashboard_endpoint)
        )
    return tuple(rows)


def _posted(
    message_id: str,
    *,
    channel: ChannelId,
    text: str,
    at: float,
    attachments: tuple[ResourceAttachment, ...] = (),
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test.context-channel"),
            ),
            at=OccurredAt(at),
        ),
        data=MessagePosted(
            channel_id=channel,
            sender_endpoint_id=context_endpoint_id(_OWNER_CONTEXT),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
            attachments=attachments,
            origin=None,
        ),
    )


class _WakeSubscription:
    def __init__(self, positions: tuple[LogPosition, ...]) -> None:
        self._positions = list(positions)
        self.closed = False
        self.received: list[LogPosition] = []

    async def receive(self) -> LogPosition:
        if not self._positions:
            raise AssertionError("stream awaited more wake hints than were published")
        position = self._positions.pop(0)
        self.received.append(position)
        return position

    async def aclose(self) -> None:
        self.closed = True


class _ChannelAccess:
    def __init__(
        self,
        *,
        channels: tuple[tuple[str, ChannelId], ...],
        posted: tuple[Message, ...],
        wake_positions: tuple[LogPosition, ...] = (),
        resources: tuple[ResourceRecord, ...] = (),
    ) -> None:
        self.frames: tuple[PositionedMessage, ...] = tuple(
            (LogPosition(index), SchemaVersion(1), message)
            for index, message in enumerate(posted, start=1)
        )
        self.context = HeldContext(_context_record())
        self.context.write(lambda tx: tx.put(*_conversation_rows(channels), *resources))
        for message in posted:
            data = MessagePosted.model_validate(message.data)
            command = PostCommunicationMessage.model_validate(
                {
                    **dict(data),
                    "message_id": message.meta.id,
                    "occurred_at": message.meta.at,
                    "reply_to": None,
                }
            )
            self.context.write(lambda tx, command=command: post_message(tx, command))
        self.subscription = _WakeSubscription(wake_positions)
        self.read_limits: list[int] = []
        self.trace: list[str] = []
        self.withhold_first_read = False

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        del call
        if context_id != _OWNER_CONTEXT:
            raise KeyError(context_id)
        return self.context.ask(question, position=LogPosition(len(self.frames)))

    async def now(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow:
        return await self.read(call_context, context_id, context_now)

    def subscribe(self, context_id: ContextId) -> _WakeSubscription:
        if context_id != _OWNER_CONTEXT:
            raise KeyError(context_id)
        self.trace.append("subscribe")
        return self.subscription

    async def read_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> tuple[PositionedMessage, ...]:
        if context_id != _OWNER_CONTEXT:
            raise KeyError(context_id)
        self.read_limits.append(limit)
        self.trace.append("read_after")
        if self.withhold_first_read:
            self.withhold_first_read = False
            return ()
        return tuple(frame for frame in self.frames if frame[0] > position)[:limit]


def _boundary_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("context-channel-stream"),
        principal_id=None,
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.PUBLIC,
        trace_context=BoundaryTraceContext(),
    )


async def _open_channel_stream(
    access: _ChannelAccess,
    channel_id: ChannelId,
    *,
    after_cursor: str | None,
) -> AsyncIterator[ChannelEvent]:
    return (
        await ChannelUseCases(access).open_stream(
            _OWNER_CONTEXT,
            channel_id,
            after_cursor=after_cursor,
            call_context=_boundary_context(),
        )
    ).unwrap()


def _two_channel_access(
    *, wake_positions: tuple[LogPosition, ...] = ()
) -> tuple[_ChannelAccess, ChannelId, ChannelId]:
    channel_one = ChannelId("owner-conversation")
    channel_two = ChannelId("parent-conversation")
    access = _ChannelAccess(
        channels=(
            ("Owner conversation", channel_one),
            ("Parent conversation", channel_two),
        ),
        posted=(
            _posted("m-1", channel=channel_one, text="first", at=10.0),
            _posted("m-2", channel=channel_two, text="other", at=11.0),
            _posted("m-3", channel=channel_one, text="second", at=12.0),
        ),
        wake_positions=wake_positions,
    )
    return access, channel_one, channel_two


async def _do(
    store: ContextStore, name: str, data: object, label: str
) -> tuple[str, ...]:
    return await commit(store, EVENT_COMMANDS, name, data, command_id=label)


@asynccontextmanager
async def _registered(
    database: Path, source: RuntimeEventSourceSpec
) -> AsyncIterator[ContextStore]:
    """A stored Context whose Agent subscribed to `source` at the start."""

    store = await open_context_store(database / "domain.db", *CONVERSATION_ROWS)
    try:
        assert await _do(
            store,
            REGISTER_EVENT_SUBSCRIPTION,
            RegisterEventSubscription(
                subscription=_subscription(source),
                event_message_id=MessageId("event-registered"),
                schedule_message_id=MessageId("schedule-registered")
                if isinstance(source, TimerEventSource)
                else None,
                occurred_at=_REGISTERED_AT,
            ),
            "register",
        ) == (str(EVENT_SUBSCRIPTION_REGISTERED),)
        yield store
    finally:
        await store.log.close()


async def _record(store: ContextStore) -> EventSubscriptionRecord:
    held = await store.read(lambda rows: rows.get(SUBSCRIPTION, str(_SUBSCRIPTION)))
    assert held is not None
    return held


async def _times(store: ContextStore) -> dict[str, float]:
    """The times that are still waited for."""

    return {
        str(row.schedule_id): float(row.due_at)
        for row in await store.read(lambda rows: rows.where(SCHEDULE, "live", "1"))
    }


async def _told(store: ContextStore) -> EventFired:
    """The one firing the Agent was given to read."""

    (told,) = await store.read(lambda rows: rows.all(INPUT))
    assert told.name == EVENT_FIRED
    return EventFired.model_validate(told.body)


def _fire_command(
    schedule_id: ScheduleId,
    *,
    next_schedule: MessageId | None,
    fired_at: OccurredAt | None = None,
) -> FireEventTimer:
    return FireEventTimer(
        schedule_id=schedule_id,
        fired_at=(
            fired_at
            if fired_at is not None
            else OccurredAt(float(_REGISTERED_AT) + 3600.0)
        ),
        schedule_message_id=MessageId("schedule-fired"),
        event_message_id=MessageId("event-fired"),
        next_schedule_message_id=next_schedule,
    )


def test_invalid_webhook_endpoint_fails_before_subscription() -> None:
    with pytest.raises(ValidationError, match="endpoint_id must be non-empty"):
        WebhookSourceTool()("")


def test_invalid_timer_delay_fails_before_subscription() -> None:
    with pytest.raises(ValidationError, match="seconds must be > 0"):
        TimerAfterSourceTool()(0.0)


def test_invalid_file_watch_path_fails_before_subscription() -> None:
    with pytest.raises(ValidationError, match="paths must be non-empty"):
        FileWatchSourceTool()([])


async def on_tick(event: dict[str, object]) -> None:
    del event


def on_tick_now(event: dict[str, object]) -> None:
    del event


@pytest.mark.parametrize(
    ("action", "refusal"),
    [
        (lambda event: event, "async def"),
        (on_tick_now, "async def"),
    ],
)
async def test_an_action_that_is_not_an_async_def_is_refused_before_subscription(
    action: object, refusal: str
) -> None:
    ctx = _RecordingSandboxCtx(str(_SUBSCRIPTION))
    tool = SubscribeTool()
    tool.setup(ctx)

    with pytest.raises(TypeError, match=refusal):
        await tool(TimerEverySourceTool()(60.0, max_fires=3), action)

    assert ctx.calls == []


async def test_a_nested_action_is_refused_before_subscription() -> None:
    async def nested(event: dict[str, object]) -> None:
        del event

    ctx = _RecordingSandboxCtx(str(_SUBSCRIPTION))
    tool = SubscribeTool()
    tool.setup(ctx)

    with pytest.raises(TypeError, match="top level"):
        await tool(TimerEverySourceTool()(60.0, max_fires=3), nested)

    assert ctx.calls == []


async def test_an_action_is_registered_by_its_name_and_definition() -> None:
    ctx = _RecordingSandboxCtx(str(_SUBSCRIPTION))
    tool = SubscribeTool()
    tool.setup(ctx)

    handle = await tool(
        TimerEverySourceTool()(60.0, max_fires=3), on_tick, notify="always"
    )

    ((name, arguments),) = ctx.calls
    assert name == "event.register_subscription"
    assert arguments["action"] == {
        "name": "on_tick",
        "code": "async def on_tick(event: dict[str, object]) -> None:\n    del event\n",
    }
    assert arguments["notify"] == "always"
    assert handle.action == EventFunctionAction.model_validate(arguments["action"])


async def test_valid_source_commits_a_context_owned_subscription(
    tmp_path: Path,
) -> None:
    ctx = _RecordingSandboxCtx(str(_SUBSCRIPTION))
    tool = SubscribeTool()
    tool.setup(ctx)

    handle = await tool(
        source=TimerEverySourceTool()(60.0, max_fires=3),
    )

    async with _registered(
        tmp_path, TimerEverySource(seconds=60.0, max_fires=3)
    ) as store:
        record = await _record(store)

    assert isinstance(handle, EventSubscriptionHandle)
    assert handle.subscription_id == str(_SUBSCRIPTION)
    assert ctx.calls[0][0] == "event.register_subscription"
    assert record.subscription.owner_context_id == _OWNER_CONTEXT


async def test_webhook_fire_retains_its_payload_without_a_follow_up_action(
    tmp_path: Path,
) -> None:
    ctx = _RecordingSandboxCtx(str(_SUBSCRIPTION))
    tool = SubscribeTool()
    tool.setup(ctx)
    await tool(
        source=WebhookSourceTool()("deploy-hook"),
    )
    runtime_source = WebhookEventSource.model_validate(ctx.calls[0][1]["source"])
    payload = {"pull_request": {"number": 7, "title": "Ship it"}}
    async with _registered(tmp_path, runtime_source) as store:
        assert await _do(
            store,
            RECORD_EXTERNAL_EVENT_FIRE,
            RecordExternalEventFire(
                subscription_id=_SUBSCRIPTION,
                source=WebhookEventValue(
                    endpoint_id="deploy-hook",
                    event_name="pull_request",
                    headers=(),
                    payload=payload,
                    occurred_at=OccurredAt(float(_REGISTERED_AT) + 5.0),
                ),
                instance_delivery_message_id=MessageId("ingress-delivery"),
                event_message_id=MessageId("event-fired"),
                occurred_at=OccurredAt(float(_REGISTERED_AT) + 5.0),
            ),
            "fire",
        ) == (str(EVENT_FIRED),)
        assert (await _record(store)).fire_count == 1
        assert (await _told(store)).source.payload == payload


async def test_a_firing_without_an_action_carries_none(tmp_path: Path) -> None:
    async with _registered(tmp_path, TimerEverySource(seconds=60.0, max_fires=1)) as (
        store
    ):
        await _do(
            store,
            FIRE_EVENT_TIMER,
            _fire_command(
                derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1)),
                next_schedule=None,
            ),
            "fire",
        )

        assert (await _record(store)).fire_count == 1
        assert (await _told(store)).action is None


async def test_exhausted_one_shot_source_releases_its_pending_schedule(
    tmp_path: Path,
) -> None:
    async with _registered(tmp_path, TimerEverySource(seconds=60.0, max_fires=1)) as (
        store
    ):
        messages = await _do(
            store,
            FIRE_EVENT_TIMER,
            _fire_command(
                derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1)),
                next_schedule=None,
            ),
            "fire",
        )

        assert messages == (str(EVENT_FIRED),)
        assert await _times(store) == {}


async def test_repeating_source_uses_its_documented_interval_schedule(
    tmp_path: Path,
) -> None:
    schedule_id = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1))
    async with _registered(
        tmp_path, TimerEverySourceTool()(90.0, max_fires=3)
    ) as store:
        first_due = (await _times(store))[schedule_id]

        messages = await _do(
            store,
            FIRE_EVENT_TIMER,
            _fire_command(
                schedule_id,
                next_schedule=MessageId("schedule-registered-2"),
                fired_at=OccurredAt(first_due),
            ),
            "fire",
        )
        following = await _times(store)
    next_schedule_id = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(2))

    assert first_due == float(_REGISTERED_AT) + 90.0
    assert messages == (str(EVENT_FIRED),)
    assert following == {next_schedule_id: first_due + 90.0}


async def test_cron_source_uses_its_documented_schedule(tmp_path: Path) -> None:
    async with _registered(
        tmp_path, TimerCronSourceTool()("0 9 * * *", max_fires=3)
    ) as store:
        times = await _times(store)

    expected = datetime(2026, 1, 1, 9, 0, tzinfo=UTC).timestamp()
    assert times == {derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1)): expected}


async def test_at_source_uses_its_documented_absolute_schedule(
    tmp_path: Path,
) -> None:
    fire_at = datetime(2026, 3, 4, 12, 30, tzinfo=UTC).timestamp()
    async with _registered(tmp_path, TimerAtSourceTool()(fire_at)) as store:
        times = await _times(store)

    assert times == {derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1)): fire_at}


async def test_channel_stream_is_scoped_to_the_requested_context_channel() -> None:
    access, channel_one, _channel_two = _two_channel_access()
    stream = await _open_channel_stream(
        access,
        channel_one,
        after_cursor=encode_message_log_cursor(
            LogPosition(0), context_id=_OWNER_CONTEXT, channel_id=channel_one
        ),
    )

    first = await anext(stream)
    second = await anext(stream)
    await stream.aclose()

    assert first.data is not None
    assert second.data is not None
    assert [first.data.message_id, second.data.message_id] == ["m-1", "m-3"]


async def test_channel_stream_delivers_messages_in_canonical_order() -> None:
    access, channel_one, _channel_two = _two_channel_access()
    stream = await _open_channel_stream(
        access,
        channel_one,
        after_cursor=encode_message_log_cursor(
            LogPosition(0), context_id=_OWNER_CONTEXT, channel_id=channel_one
        ),
    )

    cursors = [(await anext(stream)).cursor, (await anext(stream)).cursor]
    await stream.aclose()

    assert [
        decode_message_log_checkpoint(
            cursor, context_id=_OWNER_CONTEXT, channel_id=channel_one
        )
        for cursor in cursors
    ] == [(LogPosition(1), 0), (LogPosition(3), 0)]


async def test_channel_stream_reads_durable_history_after_a_live_wake() -> None:
    access, channel_one, _channel_two = _two_channel_access(
        wake_positions=(LogPosition(3),)
    )
    access.withhold_first_read = True
    stream = await _open_channel_stream(
        access,
        channel_one,
        after_cursor=encode_message_log_cursor(
            LogPosition(0), context_id=_OWNER_CONTEXT, channel_id=channel_one
        ),
    )

    event = await anext(stream)
    await stream.aclose()

    assert access.trace == ["subscribe", "read_after", "read_after"]
    assert access.subscription.received == [LogPosition(3)]
    assert event.data is not None
    assert event.data.message_id == "m-1"


async def test_channel_stream_bounds_backlog_reads() -> None:
    access, channel_one, _channel_two = _two_channel_access()
    stream = await _open_channel_stream(
        access,
        channel_one,
        after_cursor=encode_message_log_cursor(
            LogPosition(0), context_id=_OWNER_CONTEXT, channel_id=channel_one
        ),
    )

    await anext(stream)
    await stream.aclose()

    assert access.read_limits == [256]


async def test_late_channel_subscriber_can_replay_the_documented_backlog() -> None:
    access, channel_one, _channel_two = _two_channel_access()
    live_only = await _open_channel_stream(access, channel_one, after_cursor=None)
    await live_only.aclose()
    late = await _open_channel_stream(
        access,
        channel_one,
        after_cursor=encode_message_log_cursor(
            LogPosition(0), context_id=_OWNER_CONTEXT, channel_id=channel_one
        ),
    )

    replayed = [(await anext(late)).data, (await anext(late)).data]
    await late.aclose()

    assert access.read_limits[0] == 256
    assert [item.message_id for item in replayed if item is not None] == ["m-1", "m-3"]


async def test_closing_a_channel_stream_closes_its_subscription() -> None:
    access, channel_one, _channel_two = _two_channel_access()
    stream = await _open_channel_stream(
        access,
        channel_one,
        after_cursor=encode_message_log_cursor(
            LogPosition(0), context_id=_OWNER_CONTEXT, channel_id=channel_one
        ),
    )

    await anext(stream)
    await stream.aclose()

    assert access.subscription.closed is True
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


async def test_heavy_channel_payload_is_projected_without_unsafe_raw_data() -> None:
    channel = ChannelId("owner-conversation")
    digest = ResourceDigest("a" * 64)
    heavy = _posted(
        "m-heavy",
        channel=channel,
        text="report",
        at=10.0,
        attachments=(
            ResourceAttachment(
                resource_id=ResourceId("resource-report"), name="report.bin"
            ),
        ),
    )
    resource = ResourceRecord(
        resource_id=ResourceId("resource-report"),
        digest=digest,
        size=ByteCount(6),
        media_type=MediaType("application/octet-stream"),
        locator=canonical_resource_locator(digest),
    )
    access = _ChannelAccess(
        channels=(("Owner conversation", channel),),
        posted=(heavy,),
        resources=(resource,),
    )
    stream = await _open_channel_stream(
        access,
        channel,
        after_cursor=encode_message_log_cursor(
            LogPosition(0), context_id=_OWNER_CONTEXT, channel_id=channel
        ),
    )

    event = await anext(stream)
    await stream.aclose()

    assert event.kind is ChannelEventKind.MESSAGE
    assert event.data is not None
    projected = event.data.model_dump(mode="json")
    assert projected["attachments"] == [
        {
            "resource_id": "resource-report",
            "name": "report.bin",
            "media_type": "application/octet-stream",
        }
    ]
