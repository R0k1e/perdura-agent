"""Behavior contracts for Context-owned Event subscriptions and scheduling."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FireEventTimer,
    FireOrdinal,
    RecordExternalEventFire,
    RegisterEventSubscription,
    RuntimeEventSourceSpec,
    SubscriptionId,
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
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    ChannelCreated,
    EndpointRegistered,
    MemberAdded,
    MessagePosted,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.context.events.commands import (
    decide_fire_event_timer,
    decide_record_external_event_fire,
    decide_register_event_subscription,
    derive_event_schedule_id,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_REGISTERED,
    reduce_event_message,
)
from perdura.kernel.context.events.models import EventFired, EventState
from perdura.kernel.context.events.projections import build_context_events
from perdura.kernel.context.events.timer_reduction import reduce_event_timer
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    SchedulePhase,
    ScheduleState,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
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

_OWNER_CONTEXT = ContextId("owner-context")
_SUBSCRIPTION = SubscriptionId("subscription-events-1")
_REGISTERED_AT = OccurredAt(datetime(2026, 1, 1, tzinfo=UTC).timestamp())


class _RecordingSandboxCtx:
    def __init__(self, subscription_id: str) -> None:
        self._subscription_id = subscription_id
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def sys_call(self, name: str, arguments: dict[str, object]) -> object:
        self.calls.append((name, dict(arguments)))
        return {"subscription_id": self._subscription_id}


class _EventQueryAccess:
    def __init__(
        self, state: ContextState, frames: tuple[PositionedMessage, ...]
    ) -> None:
        self._state = state
        self._frames = frames

    async def context_snapshot(self, context_id: ContextId) -> ContextState:
        if context_id != _OWNER_CONTEXT:
            raise KeyError(context_id)
        return self._state

    async def context_read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> tuple[PositionedMessage, ...]:
        if context_id != _OWNER_CONTEXT:
            raise KeyError(context_id)
        selected = tuple(
            frame
            for frame in self._frames
            if frame[0] > after and frame[2].meta.name == name
        )
        return selected[:limit]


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


def _one_shot_subscription() -> EventSubscription:
    return _subscription(TimerEverySource(seconds=60.0, max_fires=1))


def _context_state(
    *,
    log_position: int,
    events: EventState,
    schedules: ScheduleState | None = None,
) -> ContextState:
    return ContextState(
        log_position=LogPosition(log_position),
        record=ContextRecord(
            context_id=_OWNER_CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Event owner",
            instructions="Own the Event subscription",
        ),
        events=events,
        schedules=ScheduleState() if schedules is None else schedules,
    )


def _communication_fact(
    message_id: str, name: MessageName, data: object, *, at: float
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test.context-channel"),
            ),
            at=OccurredAt(at),
        ),
        data=data,
    )


def _channel_communication(
    channels: tuple[tuple[str, ChannelId], ...], posted: tuple[Message, ...]
) -> CommunicationState:
    context_endpoint = context_endpoint_id(_OWNER_CONTEXT)
    dashboard_endpoint = dashboard_endpoint_id(_OWNER_CONTEXT)
    facts = [
        _communication_fact(
            "context-endpoint",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=context_endpoint,
                    descriptor=ContextEndpointDescriptor(
                        kind=EndpointKind.CONTEXT,
                        context_id=_OWNER_CONTEXT,
                        display_name="Owner",
                        role="Research",
                        driver=LlmDriverSpec(description="Owns this Context."),
                    ),
                )
            ),
            at=1.0,
        ),
        _communication_fact(
            "dashboard-endpoint",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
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
                )
            ),
            at=2.0,
        ),
    ]
    for index, (label, channel_id) in enumerate(channels):
        facts.extend(
            (
                _communication_fact(
                    f"channel-{index}",
                    CHANNEL_CREATED,
                    ChannelCreated(
                        channel=ChannelDefinition(
                            channel_id=channel_id, name=ChannelName(label)
                        )
                    ),
                    at=float(index + 3),
                ),
                _communication_fact(
                    f"member-context-{index}",
                    MEMBER_ADDED,
                    MemberAdded(channel_id=channel_id, endpoint_id=context_endpoint),
                    at=float(index + 4),
                ),
                _communication_fact(
                    f"member-dashboard-{index}",
                    MEMBER_ADDED,
                    MemberAdded(channel_id=channel_id, endpoint_id=dashboard_endpoint),
                    at=float(index + 5),
                ),
            )
        )
    facts.extend(posted)
    communication = CommunicationState()
    for fact in facts:
        communication = reduce_communication(communication, fact)
    return communication


def _posted(
    message_id: str,
    *,
    channel: ChannelId,
    text: str,
    at: float,
    attachments: tuple[ResourceAttachment, ...] = (),
) -> Message:
    return _communication_fact(
        message_id,
        MESSAGE_POSTED,
        MessagePosted(
            channel_id=channel,
            sender_endpoint_id=context_endpoint_id(_OWNER_CONTEXT),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
            attachments=attachments,
            origin=None,
        ),
        at=at,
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
        resources: ResourceState | None = None,
    ) -> None:
        self.frames: tuple[PositionedMessage, ...] = tuple(
            (LogPosition(index), SchemaVersion(1), message)
            for index, message in enumerate(posted, start=1)
        )
        self.state = _context_state(
            log_position=len(posted), events=EventState()
        ).model_copy(
            update={
                "communication": _channel_communication(channels, posted),
                "resources": (
                    ResourceState(scope=ResourceScope.CONTEXT)
                    if resources is None
                    else resources
                ),
            }
        )
        self.subscription = _WakeSubscription(wake_positions)
        self.read_limits: list[int] = []
        self.trace: list[str] = []
        self.withhold_first_read = False

    async def snapshot(self, call_context, context_id: ContextId) -> ContextState:
        del call_context
        if context_id != _OWNER_CONTEXT:
            raise KeyError(context_id)
        return self.state

    async def current(self, call_context, context_id: ContextId) -> ContextState:
        return await self.snapshot(call_context, context_id)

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


def _register_messages(
    subscription: EventSubscription,
) -> tuple[Message, ...]:
    return decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=subscription,
            event_message_id=MessageId("event-registered"),
            schedule_message_id=MessageId("schedule-registered"),
            occurred_at=_REGISTERED_AT,
        ),
        EventState(),
        ScheduleState(),
        owner_ended=False,
    )


def _positioned(*messages: Message) -> tuple[PositionedMessage, ...]:
    return tuple(
        (LogPosition(position), SchemaVersion(1), message)
        for position, message in enumerate(messages, start=1)
    )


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


async def test_valid_source_commits_a_context_owned_subscription() -> None:
    ctx = _RecordingSandboxCtx(str(_SUBSCRIPTION))
    tool = SubscribeTool()
    tool.setup(ctx)

    handle = await tool(
        source=TimerEverySourceTool()(60.0, max_fires=3),
    )

    (registered,) = _register_messages(
        _subscription(TimerEverySource(seconds=60.0, max_fires=3))
    )
    state = reduce_event_message(EventState(), registered)
    record = state.require(_SUBSCRIPTION)

    assert isinstance(handle, EventSubscriptionHandle)
    assert handle.subscription_id == str(_SUBSCRIPTION)
    assert ctx.calls[0][0] == "event.register_subscription"
    assert registered.meta.name == EVENT_SUBSCRIPTION_REGISTERED
    assert record.subscription.owner_context_id == _OWNER_CONTEXT


async def test_webhook_fire_retains_its_payload_without_a_follow_up_action() -> None:
    ctx = _RecordingSandboxCtx(str(_SUBSCRIPTION))
    tool = SubscribeTool()
    tool.setup(ctx)
    await tool(
        source=WebhookSourceTool()("deploy-hook"),
    )
    runtime_source = WebhookEventSource.model_validate(ctx.calls[0][1]["source"])
    subscription = _subscription(runtime_source)
    registered = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=subscription,
            event_message_id=MessageId("event-registered"),
            schedule_message_id=None,
            occurred_at=_REGISTERED_AT,
        ),
        EventState(),
        ScheduleState(),
        owner_ended=False,
    )[0]
    state = reduce_event_message(EventState(), registered)
    payload = {"pull_request": {"number": 7, "title": "Ship it"}}
    fired = decide_record_external_event_fire(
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
        state,
    )[0]
    assert reduce_event_message(state, fired).require(_SUBSCRIPTION).fire_count == 1

    assert fired.meta.name == EVENT_FIRED
    assert EventFired.model_validate(fired.data).source.payload == payload


async def test_a_firing_without_an_action_carries_none() -> None:
    (registered,) = _register_messages(_one_shot_subscription())
    events = reduce_event_message(EventState(), registered)
    schedules = reduce_event_timer(ScheduleState(), EventState(), registered)
    schedule_id = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1))
    (fired,) = decide_fire_event_timer(
        _fire_command(schedule_id, next_schedule=None), events, schedules
    )
    assert reduce_event_message(events, fired).require(_SUBSCRIPTION).fire_count == 1

    assert EventFired.model_validate(fired.data).action is None


async def test_one_shot_source_projects_as_exhausted_after_its_fire() -> None:
    (registered,) = _register_messages(_one_shot_subscription())
    events = reduce_event_message(EventState(), registered)
    schedules = reduce_event_timer(ScheduleState(), EventState(), registered)
    schedule_id = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1))
    (fired,) = decide_fire_event_timer(
        _fire_command(schedule_id, next_schedule=None), events, schedules
    )
    schedules = reduce_event_timer(schedules, events, fired)
    events = reduce_event_message(events, fired)
    context = _context_state(log_position=2, events=events, schedules=schedules)
    access = _EventQueryAccess(
        context,
        _positioned(registered, fired),
    )

    views = await build_context_events(access, _OWNER_CONTEXT)

    assert [view.status for view in views] == [EventSubscriptionStatus.EXHAUSTED]
    assert views[0].owner_context_id == str(_OWNER_CONTEXT)
    assert views[0].fire_count == 1


def test_exhausted_one_shot_source_releases_its_pending_schedule() -> None:
    (registered,) = _register_messages(_one_shot_subscription())
    events = reduce_event_message(EventState(), registered)
    schedules = reduce_event_timer(ScheduleState(), EventState(), registered)
    schedule_id = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1))

    messages = decide_fire_event_timer(
        _fire_command(schedule_id, next_schedule=None), events, schedules
    )
    released = reduce_event_timer(schedules, events, messages[0])

    assert tuple(message.meta.name for message in messages) == (EVENT_FIRED,)
    assert released.require(schedule_id).phase is not SchedulePhase.PENDING
    assert not [
        record
        for record in released.schedules
        if record.phase is SchedulePhase.PENDING
        and isinstance(record.target, EventTimerTarget)
    ]


async def test_repeating_source_uses_its_documented_interval_schedule() -> None:
    (registered,) = _register_messages(
        _subscription(TimerEverySourceTool()(90.0, max_fires=3))
    )
    events = reduce_event_message(EventState(), registered)
    schedules = reduce_event_timer(ScheduleState(), EventState(), registered)
    schedule_id = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1))
    first_due = schedules.require(schedule_id).due_at

    messages = decide_fire_event_timer(
        _fire_command(
            schedule_id,
            next_schedule=MessageId("schedule-registered-2"),
            fired_at=OccurredAt(float(first_due)),
        ),
        events,
        schedules,
    )
    rearmed = reduce_event_timer(schedules, events, messages[0])
    next_schedule_id = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(2))

    assert float(first_due) == float(_REGISTERED_AT) + 90.0
    assert tuple(message.meta.name for message in messages) == (EVENT_FIRED,)
    assert float(rearmed.require(next_schedule_id).due_at) == float(first_due) + 90.0


async def test_cron_source_uses_its_documented_schedule() -> None:
    (registered,) = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=_subscription(TimerCronSourceTool()("0 9 * * *", max_fires=3)),
            event_message_id=MessageId("event-registered"),
            schedule_message_id=MessageId("schedule-registered"),
            occurred_at=_REGISTERED_AT,
        ),
        EventState(),
        ScheduleState(),
        owner_ended=False,
    )
    schedules = reduce_event_timer(ScheduleState(), EventState(), registered)
    schedule_id = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1))

    expected = datetime(2026, 1, 1, 9, 0, tzinfo=UTC).timestamp()
    assert float(schedules.require(schedule_id).due_at) == expected
    assert registered.meta.name == EVENT_SUBSCRIPTION_REGISTERED


async def test_at_source_uses_its_documented_absolute_schedule() -> None:
    fire_at = datetime(2026, 3, 4, 12, 30, tzinfo=UTC).timestamp()
    (registered,) = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=_subscription(TimerAtSourceTool()(fire_at)),
            event_message_id=MessageId("event-registered"),
            schedule_message_id=MessageId("schedule-registered"),
            occurred_at=_REGISTERED_AT,
        ),
        EventState(),
        ScheduleState(),
        owner_ended=False,
    )
    schedules = reduce_event_timer(ScheduleState(), EventState(), registered)
    schedule_id = derive_event_schedule_id(_SUBSCRIPTION, FireOrdinal(1))

    assert registered.meta.name == EVENT_SUBSCRIPTION_REGISTERED
    assert float(schedules.require(schedule_id).due_at) == fire_at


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
    resources = ResourceState(
        scope=ResourceScope.CONTEXT,
        records=(
            ResourceRecord(
                resource_id=ResourceId("resource-report"),
                digest=digest,
                size=ByteCount(6),
                media_type=MediaType("application/octet-stream"),
                locator=canonical_resource_locator(digest),
            ),
        ),
    )
    access = _ChannelAccess(
        channels=(("Owner conversation", channel),),
        posted=(heavy,),
        resources=resources,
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
