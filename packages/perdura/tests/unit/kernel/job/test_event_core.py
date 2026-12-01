from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.python_values import python_value_ref
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.syscall import (
    EventOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import resolve_message_source_authority
from perdura.abi.plugin.endpoint import EndpointKind, context_endpoint_id
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    RECORD_EXTERNAL_EVENT_FIRE,
    UPDATE_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    CodeActionSpec,
    EventSubscription,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FileChangeKind,
    FileEventSource,
    FileEventValue,
    FireEventTimer,
    FireOrdinal,
    MsgActionSpec,
    RecordExternalEventFire,
    RegisterEventSubscription,
    ResumeEventSubscription,
    SpawnActionSpec,
    SpawnHoldReason,
    SubscriptionId,
    TimerEventValue,
    TimerEverySource,
    UpdateEventSubscription,
    WebhookEventSource,
    WebhookEventValue,
)
from perdura.abi.plugin.webhook import WebhookHeader
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.shell_arguments import ShellSpawnArguments
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.event_use_cases import EventUseCases
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
)
from perdura.kernel.communication.reducer import CommunicationState, EndpointProjection
from perdura.kernel.context.events.commands import (
    decide_cancel_event_subscription,
    decide_fire_event_timer,
    decide_record_external_event_fire,
    decide_register_event_subscription,
    decide_resume_event_subscription,
    decide_update_event_subscription,
    derive_event_schedule_id,
)
from perdura.kernel.context.events.definitions import (
    EventCommandDependencies,
    event_command_definitions,
    event_message_definitions,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
    EVENT_SUBSCRIPTION_CANCELLED,
    EVENT_SUBSCRIPTION_REGISTERED,
    EVENT_SUBSCRIPTION_RESUMED,
    EVENT_SUBSCRIPTION_UPDATED,
    close_subscriptions_of_ended_owners,
    reduce_event_message,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventState,
    EventSubscriptionRecord,
)
from perdura.kernel.context.events.projections import (
    WITHDRAWN_CODE_RESOURCE,
    build_context_event_activity,
    build_context_events,
)
from perdura.kernel.context.events.timer_reduction import reduce_event_timer
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    ScheduleCancelReason,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRegistered,
    ScheduleState,
)
from perdura.kernel.context.scheduling.reducer import reduce_schedule_registered
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RequestId,
    RunId,
    RuntimeComponentId,
    ScheduleId,
    SchemaVersion,
)
from pydantic import BaseModel

_OWNER_CONTEXT_ID = ContextId("owner-context")


def _subscription(
    action: MsgActionSpec | CodeActionSpec | SpawnActionSpec,
    subscription_id: str = "subscription-1",
    owner_context_id: ContextId = _OWNER_CONTEXT_ID,
) -> EventSubscription:
    return EventSubscription(
        filesystem_source=None,
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=subscription_id,
        owner_context_id=owner_context_id,
        source=TimerEverySource(seconds=5.0, max_fires=2),
        action=action,
    )


def _file_subscription(root: Path, text: str, *, changes=None) -> EventSubscription:
    source = FileEventSource(
        paths=("workspace/*.txt",), **({"changes": changes} if changes else {})
    )
    return EventSubscription(
        subscription_id=SubscriptionId("subscription-1"),
        owner_context_id=_OWNER_CONTEXT_ID,
        registered_by_run_id=RunId("file-registering-run"),
        source=source,
        filesystem_source=prepared_host_watch_source(root),
        action=MsgActionSpec(text=text),
        origin=EventSubscriptionOrigin.AGENT,
    )


def test_timer_registration_arms_the_schedule_from_the_event_record() -> None:
    messages = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=_subscription(MsgActionSpec(text="wake up")),
            event_message_id=MessageId("event-registered-1"),
            schedule_message_id=MessageId("schedule-registered-1"),
            occurred_at=OccurredAt(10.0),
        ),
        EventState(),
        ScheduleState(),
        owner_ended=False,
    )

    assert tuple(message.meta.name for message in messages) == (
        EVENT_SUBSCRIPTION_REGISTERED,
    )
    (schedule,) = reduce_event_timer(
        ScheduleState(), EventState(), messages[0]
    ).schedules
    assert schedule.purpose is SchedulePurpose.EVENT_TIMER
    assert schedule.due_at == OccurredAt(15.0)
    assert isinstance(schedule.target, EventTimerTarget)
    assert schedule.target.fire_ordinal == FireOrdinal(1)


def test_recurring_timer_fire_snapshots_action_and_deterministically_rearms() -> None:
    subscription = _subscription(MsgActionSpec(text="wake up"))
    event_state = EventState().register(subscription, MessageId("registered"))
    schedule_id = ScheduleId("event:subscription-1:1")
    schedule_state = ScheduleState().model_validate(
        {
            "schedules": [
                {
                    "schedule_id": schedule_id,
                    "purpose": "event_timer",
                    "due_at": 15.0,
                    "target": {
                        "purpose": "event_timer",
                        "subscription_id": "subscription-1",
                        "fire_ordinal": 1,
                    },
                }
            ]
        }
    )

    messages = decide_fire_event_timer(
        FireEventTimer(
            schedule_id=schedule_id,
            fired_at=OccurredAt(16.0),
            schedule_message_id=MessageId("schedule-fired-1"),
            event_message_id=MessageId("event-fired-1"),
            next_schedule_message_id=MessageId("schedule-registered-2"),
        ),
        event_state,
        schedule_state,
    )

    assert tuple(message.meta.name for message in messages) == (EVENT_FIRED,)
    fired = EventFired.model_validate(messages[0].data)
    assert fired.action == subscription.action
    assert isinstance(fired.source, TimerEventValue)
    rearmed = reduce_event_timer(schedule_state, event_state, messages[0])
    assert rearmed.require(schedule_id).phase is SchedulePhase.FIRED
    next_schedule = rearmed.require(
        derive_event_schedule_id(subscription.subscription_id, FireOrdinal(2))
    )
    assert next_schedule.due_at == OccurredAt(20.0)
    assert isinstance(next_schedule.target, EventTimerTarget)
    assert next_schedule.target.fire_ordinal == FireOrdinal(2)


def test_terminal_timer_fire_does_not_rearm_after_max_fires() -> None:
    subscription = _subscription(MsgActionSpec(text="wake up"))
    event_state = EventState().register(subscription, MessageId("registered"))
    event_state = reduce_event_message(event_state, _event_fired_message(subscription))
    schedule_id = derive_event_schedule_id(subscription.subscription_id, FireOrdinal(2))
    schedule_state = _timer_schedule_state(
        schedule_id=schedule_id,
        subscription_id=subscription.subscription_id,
        fire_ordinal=FireOrdinal(2),
        due_at=OccurredAt(20.0),
    )

    messages = decide_fire_event_timer(
        FireEventTimer(
            schedule_id=schedule_id,
            fired_at=OccurredAt(20.0),
            schedule_message_id=MessageId("schedule-fired-2"),
            event_message_id=MessageId("event-fired-2"),
            next_schedule_message_id=None,
        ),
        event_state,
        schedule_state,
    )

    assert tuple(message.meta.name for message in messages) == (EVENT_FIRED,)
    (schedule,) = reduce_event_timer(schedule_state, event_state, messages[0]).schedules
    assert schedule.phase is SchedulePhase.FIRED


def test_timer_cancellation_appends_event_and_schedule_atomically() -> None:
    subscription = _subscription(MsgActionSpec(text="wake up"))
    events = EventState().register(subscription, MessageId("registered"))
    schedule_id = derive_event_schedule_id(subscription.subscription_id, FireOrdinal(1))
    schedules = _timer_schedule_state(
        schedule_id=schedule_id,
        subscription_id=subscription.subscription_id,
        fire_ordinal=FireOrdinal(1),
        due_at=OccurredAt(15.0),
    )

    messages = decide_cancel_event_subscription(
        CancelEventSubscription(
            subscription_id=subscription.subscription_id,
            event_message_id=MessageId("event-cancelled"),
            schedule_message_id=MessageId("schedule-cancelled"),
            occurred_at=OccurredAt(12.0),
        ),
        events,
        schedules,
    )

    assert tuple(message.meta.name for message in messages) == (
        EVENT_SUBSCRIPTION_CANCELLED,
        SCHEDULE_CANCELLED,
    )


def test_a_cancellation_prepared_before_the_last_firing_still_commits() -> None:
    """The caller reads a pending timer; its last firing commits before the cancel.

    The cancellation reserves the schedule cancellation's id as every caller
    does, finds nothing pending when it is decided, and still cancels the
    subscription instead of refusing the call.
    """

    subscription = _subscription(MsgActionSpec(text="wake up"))
    events = reduce_event_message(
        EventState().register(subscription, MessageId("registered")),
        _event_fired_message(subscription),
    )
    schedule_id = derive_event_schedule_id(subscription.subscription_id, FireOrdinal(2))
    schedules = _timer_schedule_state(
        schedule_id=schedule_id,
        subscription_id=subscription.subscription_id,
        fire_ordinal=FireOrdinal(2),
        due_at=OccurredAt(20.0),
    )
    (last_firing,) = decide_fire_event_timer(
        FireEventTimer(
            schedule_id=schedule_id,
            fired_at=OccurredAt(20.0),
            schedule_message_id=MessageId("schedule-fired-2"),
            event_message_id=MessageId("event-fired-2"),
            next_schedule_message_id=None,
        ),
        events,
        schedules,
    )
    schedules = reduce_event_timer(schedules, events, last_firing)
    events = reduce_event_message(events, last_firing)
    assert (
        events.require(subscription.subscription_id).status
        is EventSubscriptionStatus.EXHAUSTED
    )

    messages = decide_cancel_event_subscription(
        CancelEventSubscription(
            subscription_id=subscription.subscription_id,
            event_message_id=MessageId("event-cancelled"),
            schedule_message_id=MessageId("schedule-cancelled"),
            occurred_at=OccurredAt(20.5),
        ),
        events,
        schedules,
    )

    assert tuple(message.meta.name for message in messages) == (
        EVENT_SUBSCRIPTION_CANCELLED,
    )
    cancelled = reduce_event_message(events, messages[0])
    assert (
        cancelled.require(subscription.subscription_id).status
        is EventSubscriptionStatus.CANCELLED
    )


def test_event_message_replay_reconstructs_fire_count_and_cancellation() -> None:
    subscription = _subscription(MsgActionSpec(text="wake up"))
    registered_message = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=subscription,
            event_message_id=MessageId("registered"),
            schedule_message_id=MessageId("scheduled"),
            occurred_at=OccurredAt(10.0),
        ),
        EventState(),
        ScheduleState(),
        owner_ended=False,
    )[0]
    registered_state = reduce_event_message(EventState(), registered_message)
    fired_message = _event_fired_message(subscription)
    fired_state = reduce_event_message(registered_state, fired_message)
    cancelled_message = decide_cancel_event_subscription(
        CancelEventSubscription(
            subscription_id=subscription.subscription_id,
            event_message_id=MessageId("cancelled"),
            schedule_message_id=None,
            occurred_at=OccurredAt(20.0),
        ),
        fired_state,
        ScheduleState(),
    )[0]
    cancelled_state = reduce_event_message(fired_state, cancelled_message)

    record = cancelled_state.require(subscription.subscription_id)
    assert record.fire_count == 1
    assert record.last_fired_message_id == fired_message.meta.id
    assert record.status is EventSubscriptionStatus.CANCELLED


def test_every_subscription_status_is_reachable_from_one_record() -> None:
    subscription = _subscription(MsgActionSpec(text="wake up"))
    reported = {
        EventSubscriptionRecord(
            subscription=subscription,
            registered_message_id=MessageId("registered"),
            cancelled=cancelled,
            fire_count=fire_count,
        ).status
        for cancelled, fire_count in ((False, 0), (False, 2), (True, 0))
    }
    scheduled_shell = _subscription(
        SpawnActionSpec(call=ShellSpawnArguments(command=("true",)))
    )
    reported.add(
        EventSubscriptionRecord(
            subscription=scheduled_shell,
            registered_message_id=MessageId("registered-spawn"),
            spawn_failure_streak=3,
            spawn_hold=SpawnHoldReason.CONSECUTIVE_FAILURES,
        ).status
    )

    assert reported == frozenset(EventSubscriptionStatus)


def test_an_ended_owner_leaves_none_of_its_subscriptions_active() -> None:
    live = _subscription(MsgActionSpec(text="wake up"))
    spent = _subscription(MsgActionSpec(text="spent"), subscription_id="subscription-2")
    sibling = _subscription(
        MsgActionSpec(text="sibling"),
        subscription_id="subscription-3",
        owner_context_id=ContextId("other-context"),
    )
    events = EventState(
        subscriptions=(
            EventSubscriptionRecord(
                subscription=live,
                registered_message_id=MessageId("registered-1"),
            ),
            EventSubscriptionRecord(
                subscription=spent,
                registered_message_id=MessageId("registered-2"),
                fire_count=2,
            ),
            EventSubscriptionRecord(
                subscription=sibling,
                registered_message_id=MessageId("registered-3"),
            ),
        )
    )
    schedule_id = derive_event_schedule_id(live.subscription_id, FireOrdinal(1))
    schedules = _timer_schedule_state(
        schedule_id=schedule_id,
        subscription_id=live.subscription_id,
        fire_ordinal=FireOrdinal(1),
        due_at=OccurredAt(15.0),
    )

    closed_events, closed_schedules = close_subscriptions_of_ended_owners(
        events=events,
        schedules=schedules,
        ended_context_ids=frozenset({_OWNER_CONTEXT_ID}),
    )

    assert (
        closed_events.require(live.subscription_id).status
        is EventSubscriptionStatus.CANCELLED
    )
    # An ending it already reached is the one thing still worth reading.
    assert (
        closed_events.require(spent.subscription_id).status
        is EventSubscriptionStatus.EXHAUSTED
    )
    assert (
        closed_events.require(sibling.subscription_id).status
        is EventSubscriptionStatus.ACTIVE
    )
    released = closed_schedules.require(schedule_id)
    assert released.phase is SchedulePhase.CANCELLED
    assert released.cancel_reason is ScheduleCancelReason.OWNER_CANCELLED


@pytest.mark.parametrize("file_source", (False, True), ids=("timer", "file"))
def test_a_registration_for_an_ended_owner_is_recorded_cancelled(
    tmp_path: Path,
    file_source: bool,
) -> None:
    """A registration that commits after its owner ended is not left active.

    `close_subscriptions_of_ended_owners` only sees Contexts that close, so a
    registration landing afterwards is the decision's to
    close. It is still recorded -- what was asked for stays readable -- and a
    timer gets no schedule that would come due against it.
    """

    subscription = (
        _file_subscription(tmp_path, "wake up")
        if file_source
        else _subscription(MsgActionSpec(text="wake up"))
    )
    messages = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=subscription,
            event_message_id=MessageId("event-registered-1"),
            schedule_message_id=(
                MessageId("schedule-registered-1")
                if subscription.source.kind.value == "timer"
                else None
            ),
            occurred_at=OccurredAt(10.0),
        ),
        EventState(),
        ScheduleState(),
        owner_ended=True,
    )

    assert tuple(message.meta.name for message in messages) == (
        EVENT_SUBSCRIPTION_REGISTERED,
        EVENT_SUBSCRIPTION_CANCELLED,
    )
    events = EventState()
    for message in messages:
        events = reduce_event_message(events, message)
    assert (
        events.require(subscription.subscription_id).status
        is EventSubscriptionStatus.CANCELLED
    )


def test_closing_ended_owners_twice_changes_nothing_the_second_time() -> None:
    subscription = _subscription(MsgActionSpec(text="wake up"))
    events = EventState().register(subscription, MessageId("registered"))

    closed_events, closed_schedules = close_subscriptions_of_ended_owners(
        events=events,
        schedules=ScheduleState(),
        ended_context_ids=frozenset({_OWNER_CONTEXT_ID}),
    )
    replayed_events, replayed_schedules = close_subscriptions_of_ended_owners(
        events=closed_events,
        schedules=closed_schedules,
        ended_context_ids=frozenset({_OWNER_CONTEXT_ID}),
    )

    assert replayed_events == closed_events
    assert replayed_schedules == closed_schedules


@pytest.mark.anyio
async def test_context_event_views_are_projected_only_from_state_and_messages() -> None:
    subscription = _subscription(MsgActionSpec(text="wake up"))
    (registered,) = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=subscription,
            event_message_id=MessageId("registered"),
            schedule_message_id=MessageId("scheduled"),
            occurred_at=OccurredAt(10.0),
        ),
        EventState(),
        ScheduleState(),
        owner_ended=False,
    )
    fired = _event_fired_message(subscription)
    events = reduce_event_message(EventState(), registered)
    events = reduce_event_message(events, fired)
    state = _context_state(log_position=LogPosition(2), events=events)
    access = _EventQueryAccess(
        state,
        (
            (LogPosition(1), SchemaVersion(1), registered),
            (LogPosition(2), SchemaVersion(1), fired),
        ),
    )

    event_views = await build_context_events(access, _OWNER_CONTEXT_ID)
    activity_views = await build_context_event_activity(
        access, _OWNER_CONTEXT_ID, event_id="subscription-1"
    )

    assert len(event_views) == 1
    assert event_views[0].event_id == "subscription-1"
    assert event_views[0].action.kind.value == "msg"
    assert event_views[0].fire_count == 1
    assert event_views[0].registered_at == 10.0
    assert len(activity_views) == 1
    assert activity_views[0].activity_id == "fired"
    assert activity_views[0].occurrence.kind.value == "timer"


@pytest.mark.anyio
async def test_event_projection_is_scoped_to_its_owning_context() -> None:
    owner = _subscription(MsgActionSpec(text="wake up"))
    sibling_context = ContextId("sibling-context")
    sibling = _subscription(
        MsgActionSpec(text="wake the sibling"),
        subscription_id="subscription-2",
        owner_context_id=sibling_context,
    )
    (owner_registered,) = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=owner,
            event_message_id=MessageId("registered-1"),
            schedule_message_id=MessageId("scheduled-1"),
            occurred_at=OccurredAt(10.0),
        ),
        EventState(),
        ScheduleState(),
        owner_ended=False,
    )
    (sibling_registered,) = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=sibling,
            event_message_id=MessageId("registered-2"),
            schedule_message_id=MessageId("scheduled-2"),
            occurred_at=OccurredAt(20.0),
        ),
        EventState(),
        ScheduleState(),
        owner_ended=False,
    )
    owner_events = reduce_event_message(EventState(), owner_registered)
    sibling_events = reduce_event_message(EventState(), sibling_registered)
    owner_access = _EventQueryAccess(
        _context_state(
            context_id=_OWNER_CONTEXT_ID,
            log_position=LogPosition(1),
            events=owner_events,
        ),
        ((LogPosition(1), SchemaVersion(1), owner_registered),),
    )
    sibling_access = _EventQueryAccess(
        _context_state(
            context_id=sibling_context,
            log_position=LogPosition(1),
            events=sibling_events,
        ),
        ((LogPosition(1), SchemaVersion(1), sibling_registered),),
    )

    owner_views = await build_context_events(owner_access, _OWNER_CONTEXT_ID)
    sibling_views = await build_context_events(sibling_access, sibling_context)

    assert [(view.event_id, view.owner_context_id) for view in owner_views] == [
        ("subscription-1", str(_OWNER_CONTEXT_ID))
    ]
    assert [(view.event_id, view.owner_context_id) for view in sibling_views] == [
        ("subscription-2", str(sibling_context))
    ]


@pytest.mark.anyio
async def test_public_event_cancel_submits_canonical_context_command() -> None:
    subscription = _subscription(MsgActionSpec(text="wake up"))
    state = _context_state(
        events=EventState().register(subscription, MessageId("registered")),
    )
    runtime = _EventCommandRuntime(state)

    call = BoundaryCallContext(
        request_id=RequestId("cancel-event"),
        principal_id=None,
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.PUBLIC,
        trace_context=BoundaryTraceContext(),
    )
    result = await EventUseCases(runtime, public_base_url="").cancel_event(
        MutationCallContext(
            call=call,
            idempotency_key=IdempotencyKey("cancel-event"),
        ),
        _OWNER_CONTEXT_ID,
        SubscriptionId("subscription-1"),
    )
    cancellation = result.unwrap()

    assert cancellation.status is EventSubscriptionStatus.CANCELLED
    assert len(runtime.commands) == 1
    assert runtime.commands[0].name == CANCEL_EVENT_SUBSCRIPTION
    assert isinstance(runtime.commands[0].data, CancelEventSubscription)


def _paused_spawn_timer(
    *, fire_count: int, max_fires: int
) -> tuple[EventState, ScheduleState]:
    subscription = EventSubscription(
        filesystem_source=None,
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=SubscriptionId("subscription-1"),
        owner_context_id=_OWNER_CONTEXT_ID,
        source=TimerEverySource(seconds=5.0, max_fires=max_fires),
        action=SpawnActionSpec(call=ShellSpawnArguments(command=("false",))),
    )
    events = EventState(
        subscriptions=(
            EventSubscriptionRecord(
                subscription=subscription,
                registered_message_id=MessageId("registered"),
                fire_count=fire_count,
                spawn_failure_streak=3,
                spawn_hold=SpawnHoldReason.CONSECUTIVE_FAILURES,
            ),
        )
    )
    schedules = ScheduleState.model_validate(
        {
            "schedules": [
                {
                    "schedule_id": "paused-next",
                    "purpose": "event_timer",
                    "due_at": 20.0,
                    "target": {
                        "purpose": "event_timer",
                        "subscription_id": "subscription-1",
                        "fire_ordinal": fire_count + 1,
                    },
                    "phase": "cancelled",
                    "cancel_reason": "owner_cancelled",
                }
            ]
        }
    )
    return events, schedules


def _resume(at: float, *, scheduled: bool) -> ResumeEventSubscription:
    return ResumeEventSubscription(
        subscription_id=SubscriptionId("subscription-1"),
        event_message_id=MessageId("resumed"),
        schedule_message_id=MessageId("resume-scheduled") if scheduled else None,
        occurred_at=OccurredAt(at),
    )


def test_a_resumed_timer_fires_again_at_its_next_regular_time() -> None:
    events, schedules = _paused_spawn_timer(fire_count=3, max_fires=10)

    messages = decide_resume_event_subscription(
        _resume(33.0, scheduled=True), events, schedules
    )

    assert tuple(message.meta.name for message in messages) == (
        EVENT_SUBSCRIPTION_RESUMED,
        SCHEDULE_REGISTERED,
    )
    resumed = reduce_event_message(events, messages[0]).require(
        SubscriptionId("subscription-1")
    )
    assert resumed.status is EventSubscriptionStatus.ACTIVE
    assert resumed.spawn_failure_streak == 0
    armed = reduce_schedule_registered(schedules, messages[1].data).pending()
    assert [schedule.due_at for schedule in armed] == [OccurredAt(35.0)]
    assert [schedule.target.fire_ordinal for schedule in armed] == [FireOrdinal(4)]


def test_a_resumed_timer_with_no_firing_left_arms_nothing_and_ends() -> None:
    events, schedules = _paused_spawn_timer(fire_count=3, max_fires=3)

    messages = decide_resume_event_subscription(
        _resume(33.0, scheduled=False), events, schedules
    )

    assert tuple(message.meta.name for message in messages) == (
        EVENT_SUBSCRIPTION_RESUMED,
    )
    record = reduce_event_message(events, messages[0]).require(
        SubscriptionId("subscription-1")
    )
    assert record.status is EventSubscriptionStatus.EXHAUSTED


def test_only_a_paused_subscription_resumes() -> None:
    events, schedules = _paused_spawn_timer(fire_count=3, max_fires=10)
    active = reduce_event_message(
        events,
        decide_resume_event_subscription(
            _resume(33.0, scheduled=True), events, schedules
        )[0],
    )

    with pytest.raises(ValueError):
        decide_resume_event_subscription(
            _resume(40.0, scheduled=True), active, schedules
        )


def test_event_definitions_are_internal_and_closed() -> None:
    message_definitions = event_message_definitions(_identity_reducer)
    command_definitions = event_command_definitions(
        EventCommandDependencies(state_selector=_empty_command_state)
    )

    assert all(
        not hasattr(definition, "transform") for definition in message_definitions
    )
    assert tuple(str(definition.name) for definition in message_definitions) == (
        "event.subscription_registered",
        "event.subscription_updated",
        "event.subscription_cancelled",
        "event.subscription_resumed",
        "event.fired",
        "event.source_condition_failed",
        "event.timer_missed",
        "event.source_item_refused",
        "event.source_unavailable",
        "event.source_restored",
    )
    assert tuple(str(definition.name) for definition in command_definitions) == (
        "event.register_subscription",
        "event.update_subscription",
        "event.cancel_subscription",
        "event.resume_subscription",
        "event.record_external_fire",
        "event.record_source_failure",
        "event.fire_timer",
        "event.record_missed_timer",
    )
    assert UPDATE_EVENT_SUBSCRIPTION in {
        definition.name for definition in command_definitions
    }
    assert RECORD_EXTERNAL_EVENT_FIRE in {
        definition.name for definition in command_definitions
    }


def test_update_timer_subscription_atomically_replaces_pending_schedule() -> None:
    original = _subscription(MsgActionSpec(text="old"))
    updated = original.model_copy(update={"action": MsgActionSpec(text="new")})
    old_schedule_id = derive_event_schedule_id(original.subscription_id, FireOrdinal(1))

    messages = decide_update_event_subscription(
        UpdateEventSubscription(
            subscription=updated,
            event_message_id=MessageId("event-updated"),
            cancel_schedule_message_id=MessageId("schedule-cancelled"),
            register_schedule_message_id=MessageId("schedule-replaced"),
            occurred_at=OccurredAt(12.0),
        ),
        EventState().register(original, MessageId("event-registered")),
        _timer_schedule_state(
            schedule_id=old_schedule_id,
            subscription_id=original.subscription_id,
            fire_ordinal=FireOrdinal(1),
            due_at=OccurredAt(15.0),
        ),
    )

    assert tuple(message.meta.name for message in messages) == (
        EVENT_SUBSCRIPTION_UPDATED,
        SCHEDULE_CANCELLED,
        SCHEDULE_REGISTERED,
    )
    cancelled = messages[1]
    replacement = ScheduleRegistered.model_validate(messages[2].data)
    assert cancelled.meta.caused_by == MessageId("event-updated")
    assert replacement.schedule_id != old_schedule_id
    assert replacement.due_at == OccurredAt(17.0)

    replayed = reduce_event_message(
        EventState().register(original, MessageId("event-registered")), messages[0]
    )
    assert replayed.require(original.subscription_id).subscription == updated


def test_file_ingress_is_a_closed_event_fire_without_schedule(tmp_path: Path) -> None:
    subscription = _file_subscription(tmp_path, "file changed")
    state = EventState().register(subscription, MessageId("registered"))
    messages = decide_record_external_event_fire(
        RecordExternalEventFire(
            subscription_id=subscription.subscription_id,
            source=FileEventValue(
                path="workspace/a.txt",
                change="modified",
                occurred_at=OccurredAt(20.0),
            ),
            instance_delivery_message_id=MessageId("file-delivery"),
            event_message_id=MessageId("file-fired"),
            occurred_at=OccurredAt(20.0),
        ),
        state,
    )

    assert tuple(message.meta.name for message in messages) == (EVENT_FIRED,)
    assert messages[0].meta.caused_by == MessageId("file-delivery")


def test_file_ingress_must_match_registered_path_and_change(tmp_path: Path) -> None:
    subscription = _file_subscription(
        tmp_path, "file changed", changes=(FileChangeKind.MODIFIED,)
    )
    state = EventState().register(subscription, MessageId("registered"))

    with pytest.raises(ValueError, match="does not match"):
        decide_record_external_event_fire(
            RecordExternalEventFire(
                subscription_id=subscription.subscription_id,
                source=FileEventValue(
                    path="workspace/a.json",
                    change="modified",
                    occurred_at=OccurredAt(20.0),
                ),
                instance_delivery_message_id=MessageId("file-delivery"),
                event_message_id=MessageId("file-fired"),
                occurred_at=OccurredAt(20.0),
            ),
            state,
        )


@pytest.mark.parametrize(
    ("usd", "expected_name"),
    (
        (61_000, None),
        (59_900, EVENT_FIRED),
    ),
)
def test_webhook_condition_filters_before_event_fired(
    usd: int,
    expected_name: object,
) -> None:
    subscription = _subscription(MsgActionSpec(text="price reached")).model_copy(
        update={
            "source": WebhookEventSource(
                endpoint_id="prices",
                condition=CelCondition(
                    expression=(
                        'webhook.event_name == "price" && '
                        'webhook.payload.symbol == "BTC" && '
                        "webhook.payload.usd <= 60000"
                    )
                ),
            )
        }
    )
    state = EventState().register(subscription, MessageId("registered"))

    messages = decide_record_external_event_fire(
        RecordExternalEventFire(
            subscription_id=subscription.subscription_id,
            source=WebhookEventValue(
                endpoint_id="prices",
                event_name="price",
                headers=(WebhookHeader(name="x-source", value="exchange"),),
                payload={"symbol": "BTC", "usd": usd},
                occurred_at=OccurredAt(20.0),
            ),
            instance_delivery_message_id=MessageId(f"delivery-{usd}"),
            event_message_id=MessageId(f"fire-{usd}"),
            occurred_at=OccurredAt(20.0),
        ),
        state,
    )

    if expected_name is None:
        assert messages == ()
        return
    assert tuple(message.meta.name for message in messages) == (expected_name,)


def test_webhook_condition_error_records_failure_without_firing() -> None:
    subscription = _subscription(MsgActionSpec(text="price reached")).model_copy(
        update={
            "source": WebhookEventSource(
                endpoint_id="prices",
                condition=CelCondition(expression="webhook.payload.missing > 0"),
            )
        }
    )
    state = EventState().register(subscription, MessageId("registered"))

    messages = decide_record_external_event_fire(
        RecordExternalEventFire(
            subscription_id=subscription.subscription_id,
            source=WebhookEventValue(
                endpoint_id="prices",
                event_name="price",
                headers=(),
                payload={"symbol": "BTC"},
                occurred_at=OccurredAt(20.0),
            ),
            instance_delivery_message_id=MessageId("delivery-error"),
            event_message_id=MessageId("filter-error"),
            occurred_at=OccurredAt(20.0),
        ),
        state,
    )

    assert tuple(message.meta.name for message in messages) == (
        EVENT_SOURCE_CONDITION_FAILED,
    )
    assert messages[0].meta.caused_by is None


def test_webhook_ingress_fire_is_external_and_has_no_job_log_parent() -> None:
    subscription = _subscription(MsgActionSpec(text="order arrived")).model_copy(
        update={"source": WebhookEventSource(endpoint_id="orders")}
    )
    state = EventState().register(subscription, MessageId("registered"))

    messages = decide_record_external_event_fire(
        RecordExternalEventFire(
            subscription_id=subscription.subscription_id,
            source=WebhookEventValue(
                endpoint_id="orders",
                event_name="hmac.webhook",
                headers=(),
                payload={"order": "42"},
                occurred_at=OccurredAt(20.0),
            ),
            instance_delivery_message_id=MessageId("instance-delivery"),
            event_message_id=MessageId("webhook-fired"),
            occurred_at=OccurredAt(20.0),
        ),
        state,
    )

    assert tuple(message.meta.name for message in messages) == (EVENT_FIRED,)
    assert messages[0].meta.caused_by is None
    assert (
        resolve_message_source_authority(messages[0].meta.source, ())
        is MessageAuthority.EXTERNAL
    )


@given(
    subscription=st.text(alphabet="abc012-_", min_size=1, max_size=20),
    ordinal=st.integers(min_value=1, max_value=1000),
)
def test_event_schedule_identity_is_deterministic(
    subscription: str, ordinal: int
) -> None:
    first = derive_event_schedule_id(SubscriptionId(subscription), FireOrdinal(ordinal))
    second = derive_event_schedule_id(
        SubscriptionId(subscription), FireOrdinal(ordinal)
    )

    assert first == second


def _event_fired_message(subscription: EventSubscription) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("fired"),
            name=EVENT_FIRED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:event"),
            ),
            at=OccurredAt(15.0),
        ),
        data=EventFired(
            subscription_id=subscription.subscription_id,
            source=TimerEventValue(
                schedule_id=ScheduleId("schedule-1"),
                fired_at=OccurredAt(15.0),
                fire_ordinal=FireOrdinal(1),
            ),
            action=subscription.action,
        ),
    )


def _timer_schedule_state(
    *,
    schedule_id: ScheduleId,
    subscription_id: SubscriptionId,
    fire_ordinal: FireOrdinal,
    due_at: OccurredAt,
) -> ScheduleState:
    return ScheduleState.model_validate(
        {
            "schedules": [
                {
                    "schedule_id": schedule_id,
                    "purpose": "event_timer",
                    "due_at": due_at,
                    "target": {
                        "purpose": "event_timer",
                        "subscription_id": subscription_id,
                        "fire_ordinal": fire_ordinal,
                    },
                }
            ]
        }
    )


def _identity_reducer(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _empty_command_state(
    state: BaseModel,
) -> tuple[EventState, ScheduleState, ContextRecord]:
    if not isinstance(state, ContextState):
        raise TypeError("Event command test requires a ContextState")
    return state.events, state.schedules, state.record


class _EventQueryAccess:
    def __init__(
        self,
        state: ContextState,
        frames: tuple[PositionedMessage, ...],
    ) -> None:
        self._state = state
        self._frames = frames
        # Which names the projection asked for, so a test can state that it
        # selected rather than scanned.
        self.names_read: list[MessageName] = []

    async def context_snapshot(self, context_id: ContextId) -> ContextState:
        if context_id != self._state.record.context_id:
            raise KeyError(context_id)
        return self._state

    async def context_read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        if context_id != self._state.record.context_id:
            raise KeyError(context_id)
        self.names_read.append(name)
        selected = tuple(
            frame
            for frame in self._frames
            if frame[0] > after and frame[2].meta.name == name
        )
        return selected[:limit]


class _EventCommandRuntime:
    def __init__(self, state: ContextState) -> None:
        self._state = state
        self.commands: list[Command] = []

    @asynccontextmanager
    async def hold(self):
        yield

    async def snapshot(self, call: BoundaryCallContext, context_id: ContextId):
        del call
        if context_id != self._state.record.context_id:
            raise KeyError(context_id)
        return self._state

    def command_time(self) -> OccurredAt:
        return OccurredAt(20.0)

    async def submit(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        command: Command,
    ) -> AppendReceipt:
        del call
        if context_id != self._state.record.context_id:
            raise KeyError(context_id)
        self.commands.append(command)
        data = CancelEventSubscription.model_validate(command.data)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(data.event_message_id,),
        )


def _context_record(context_id: ContextId = _OWNER_CONTEXT_ID) -> ContextRecord:
    return ContextRecord(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Event owner",
        goal="Run Context-owned event subscriptions",
        responsible_endpoint_id=context_endpoint_id(context_id),
        opened_message_id=MessageId(f"{context_id}:opened"),
    )


def _context_state(
    *,
    context_id: ContextId = _OWNER_CONTEXT_ID,
    log_position: LogPosition | None = None,
    events: EventState | None = None,
    schedules: ScheduleState | None = None,
    operations: OperationState | None = None,
) -> ContextState:
    return ContextState(
        log_position=LogPosition(0) if log_position is None else log_position,
        record=_context_record(context_id),
        events=EventState() if events is None else events,
        schedules=ScheduleState() if schedules is None else schedules,
        operations=OperationState() if operations is None else operations,
        communication=CommunicationState(
            endpoints=(
                EndpointProjection(
                    endpoint=CommunicationEndpoint(
                        endpoint_id=context_endpoint_id(context_id),
                        descriptor=ContextEndpointDescriptor(
                            kind=EndpointKind.CONTEXT,
                            context_id=context_id,
                            display_name="Event owner",
                            role="Run Context event owner",
                            driver=LlmDriverSpec(description="Event owner fixture"),
                        ),
                    ),
                    registered_at=OccurredAt(0.0),
                ),
            )
        ),
    )


def _fire_message(subscription: EventSubscription, message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=EVENT_FIRED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:event"),
            ),
            at=OccurredAt(15.0),
        ),
        data=EventFired(
            subscription_id=subscription.subscription_id,
            source=TimerEventValue(
                schedule_id=ScheduleId("schedule-1"),
                fired_at=OccurredAt(15.0),
                fire_ordinal=FireOrdinal(1),
            ),
            action=subscription.action,
        ),
    )


@pytest.mark.anyio
async def test_each_action_kind_projects_its_ending_from_its_own_authority() -> None:
    """Message input and historical CODE effects keep separate outcome authority."""

    msg = _subscription(MsgActionSpec(text="wake up"), "sub-msg")
    code = _subscription(
        CodeActionSpec(
            name="Normalize CSV",
            program="print('go')",
            arguments_ref=python_value_ref("args"),
        ),
        "sub-code",
    )
    fires = {
        "sub-msg": _fire_message(msg, "fired-msg"),
        "sub-code": _fire_message(code, "fired-code"),
    }

    events = EventState()
    frames: list[PositionedMessage] = []
    position = 0
    for subscription in (msg, code):
        position += 1
        (registered,) = decide_register_event_subscription(
            RegisterEventSubscription(
                subscription=subscription,
                event_message_id=MessageId(
                    f"registered-{subscription.subscription_id}"
                ),
                schedule_message_id=MessageId(
                    f"scheduled-{subscription.subscription_id}"
                ),
                occurred_at=OccurredAt(10.0),
            ),
            events,
            ScheduleState(),
            owner_ended=False,
        )
        events = reduce_event_message(events, registered)
        frames.append((LogPosition(position), SchemaVersion(1), registered))
    for subscription in (msg, code):
        position += 1
        fired = fires[str(subscription.subscription_id)]
        events = reduce_event_message(events, fired)
        frames.append((LogPosition(position), SchemaVersion(1), fired))

    state = _context_state(
        log_position=LogPosition(position),
        operations=OperationState(
            operations=(
                OperationRecord(
                    host_handle_source_operation_id=None,
                    operation_id=OperationId("op-code"),
                    context_id=_OWNER_CONTEXT_ID,
                    run_id=None,
                    origin=EventOperationOrigin(
                        subscription_id=SubscriptionId("sub-code"),
                        fired_message_id=MessageId("fired-code"),
                    ),
                    request=SyscallRequest(
                        name=SyscallName("code.run"),
                        result_authority=MessageAuthority.RUNTIME,
                        arguments={},
                    ),
                    request_message_id=MessageId("op-code:requested"),
                    requested_at=OccurredAt(16.0),
                    deadline_at=OccurredAt(40.0),
                    phase=OperationPhase.SETTLED,
                    outcome=OperationOutcome.TIMED_OUT,
                    terminal_message_id=MessageId("op-code:settled"),
                    terminal_at=OccurredAt(18.0),
                    error=SyscallError(
                        category=SyscallErrorCategory.TIMEOUT,
                        code=SyscallErrorCode("deadline_exceeded"),
                        developer=DeveloperDiagnostic(
                            summary="the program exceeded its deadline"
                        ),
                        agent_sentence="the program exceeded its deadline",
                        details=None,
                    ),
                ),
            )
        ),
        events=events,
    )
    access = _EventQueryAccess(state, tuple(frames))

    activities = await build_context_event_activity(access, _OWNER_CONTEXT_ID)
    by_event = {activity.event_id: activity for activity in activities}

    assert set(by_event) == {"sub-msg", "sub-code"}
    assert by_event["sub-msg"].outcome is None
    assert by_event["sub-msg"].execution.owner_context_id == str(_OWNER_CONTEXT_ID)
    assert by_event["sub-code"].outcome is OperationOutcome.TIMED_OUT
    assert by_event["sub-code"].execution.error == "the program exceeded its deadline"
    assert by_event["sub-code"].execution.phase is OperationPhase.SETTLED
    assert set(access.names_read) == {
        EVENT_SUBSCRIPTION_REGISTERED,
        EVENT_FIRED,
        EVENT_SOURCE_CONDITION_FAILED,
    }


@pytest.mark.anyio
async def test_a_historical_code_fire_without_an_operation_is_outcome_unknown() -> None:
    code = _subscription(
        CodeActionSpec(
            name="nightly-sweep",
            program="return {'ran': True}\n",
            arguments_ref=python_value_ref("nightly-sweep"),
        ),
        "sub-code",
    )
    (registered,) = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=code,
            event_message_id=MessageId("registered"),
            schedule_message_id=MessageId("scheduled"),
            occurred_at=OccurredAt(10.0),
        ),
        EventState(),
        ScheduleState(),
        owner_ended=False,
    )
    fired = _fire_message(code, "fired-code")
    events = reduce_event_message(reduce_event_message(EventState(), registered), fired)
    state = _context_state(
        log_position=LogPosition(2),
        events=events,
    )
    access = _EventQueryAccess(
        state,
        (
            (LogPosition(1), SchemaVersion(1), registered),
            (LogPosition(2), SchemaVersion(1), fired),
        ),
    )

    activities = await build_context_event_activity(access, _OWNER_CONTEXT_ID)

    assert len(activities) == 1
    assert activities[0].outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert activities[0].execution.error == WITHDRAWN_CODE_RESOURCE
    assert activities[0].execution.operation_id is None


def test_an_event_started_operation_reports_no_originating_step() -> None:
    """An event Code action is dispatched by a fire, not by a running Step.

    Asking which Step submitted it is a fair question with the answer "none".
    Treating that as an unregistered origin made every projection read fail for
    any Context holding such an operation, which is what the Dashboard's live
    update endpoint reads on every poll.
    """

    operation = OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId("op-event-code"),
        context_id=_OWNER_CONTEXT_ID,
        run_id=None,
        origin=EventOperationOrigin(
            subscription_id=SubscriptionId("sub-code"),
            fired_message_id=MessageId("fired-code"),
        ),
        request=SyscallRequest(
            name=SyscallName("code.run"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("op-event-code:requested"),
        requested_at=OccurredAt(16.0),
        deadline_at=OccurredAt(40.0),
        phase=OperationPhase.EXECUTING,
    )

    assert OperationState(operations=(operation,)).origin_step_id(operation) is None


def _stored_without_origin(subscription_id: str) -> dict[str, object]:
    stored = _subscription(
        MsgActionSpec(text="x"), subscription_id=subscription_id
    ).model_dump(mode="json")
    del stored["origin"]
    return stored


def test_a_subscription_requires_its_recorded_origin() -> None:
    run_id = "run-1"
    runtime_ids = (
        f"event:instructions:context_shared:{run_id}",
        f"event:instructions:run_workdir:{run_id}:attempt-2",
    )

    for subscription_id in runtime_ids:
        with pytest.raises(ValueError, match="origin"):
            EventSubscription.model_validate(_stored_without_origin(subscription_id))
    with pytest.raises(ValueError, match="origin"):
        EventSubscription.model_validate(_stored_without_origin("event:0a1b2c"))


def test_a_subscription_without_a_name_decodes() -> None:
    stored = _subscription(MsgActionSpec(text="wake up")).model_dump(mode="json")
    assert stored["name"] is None
    decoded_null = EventSubscription.model_validate(stored)
    del stored["name"]
    decoded = EventSubscription.model_validate(stored)

    assert decoded_null.name is None
    assert decoded.name is None
    assert isinstance(decoded.action, MsgActionSpec)
    assert decoded.action.text == "wake up"
    assert decoded.source == _subscription(MsgActionSpec(text="wake up")).source


def test_a_stated_name_is_kept_apart_from_the_action() -> None:
    named = _subscription(MsgActionSpec(text="wake up")).model_copy(
        update={"name": "  Morning  "}
    )

    decoded = EventSubscription.model_validate(named.model_dump(mode="json"))

    assert decoded.name == "Morning"
    assert decoded.action == named.action
    assert decoded.source == named.source


@pytest.mark.parametrize("name", ["", "   ", "two\nlines", "x" * 81])
def test_a_subscription_name_must_be_one_short_line(name: str) -> None:
    stored = _subscription(MsgActionSpec(text="wake up")).model_dump(mode="json")
    stored["name"] = name

    with pytest.raises(ValueError):
        EventSubscription.model_validate(stored)


def test_a_stated_origin_is_kept_whatever_the_id_is() -> None:
    stated = _subscription(MsgActionSpec(text="x")).model_copy(
        update={"origin": EventSubscriptionOrigin.RUNTIME}
    )

    decoded = EventSubscription.model_validate(stated.model_dump(mode="json"))

    assert decoded.origin is EventSubscriptionOrigin.RUNTIME
    assert decoded == stated
