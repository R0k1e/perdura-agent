"""A subscription fires once for what it watches, and one consumer gets the firing."""

from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.conversation_rows import (
    CONVERSATION,
    CONVERSATION_ROWS,
    PERSON,
    post,
    state_facts,
)
from helpers.python_values import encoded_python_value
from helpers.row_commands import commit, refuse
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    FIRE_EVENT_TIMER,
    RECORD_EXTERNAL_EVENT_FIRE,
    REGISTER_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    UPDATE_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FireEventTimer,
    FireOrdinal,
    MessageEventSource,
    MessageEventValue,
    RecordExternalEventFire,
    RegisterEventSubscription,
    ResumeEventSubscription,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerAtSource,
    TimerEverySource,
    UpdateEventSubscription,
    WebhookEventSource,
    WebhookEventValue,
    WorkItemEventPhase,
    WorkItemEventSource,
    WorkItemEventValue,
)
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.context.code_run_state import CodeRunSubmission
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.commands import (
    RECORD_MISSED_EVENT_TIMER,
    RecordMissedEventTimer,
    derive_event_schedule_id,
)
from perdura.kernel.context.events.firing_rows import (
    FIRING_COMMANDS,
    dispatchable_firings,
    fire_for_work,
    hold_subscription,
    take_pending_firing,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    EventTimerMissed,
)
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.kernel.context.events.subscription_rows import SUBSCRIPTION_COMMANDS
from perdura.kernel.context.routing import (
    CLAIM_MESSAGE_FOR_SUBSCRIPTION,
    ClaimMessageForSubscription,
)
from perdura.kernel.context.rows import (
    INPUT,
    PENDING_FIRING,
    SCHEDULE,
    SUBSCRIPTION,
)
from perdura.kernel.context.scheduling.definitions import CANCEL_SCHEDULE
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    ScheduleCancelReason,
    SchedulePhase,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    ScheduleId,
    WorkItemId,
)

_COMMANDS = {**FIRING_COMMANDS, **SUBSCRIPTION_COMMANDS}
_WATCH = SubscriptionId("watch")
_ACTION = EventFunctionAction(name="handle", code="async def handle(event):\n    pass")
_FIRST = derive_event_schedule_id(_WATCH, FireOrdinal(1))
_SECOND = derive_event_schedule_id(_WATCH, FireOrdinal(2))


def _subscription(
    source, *, action=None, subscription_id=_WATCH, owner=CONTEXT
) -> EventSubscription:
    return EventSubscription(
        subscription_id=subscription_id,
        owner_context_id=owner,
        source=source,
        filesystem_source=None,
        action=action,
        origin=EventSubscriptionOrigin.AGENT,
    )


def _registration(
    source, *, timer: bool = False, name: str = "registered", **fields
) -> RegisterEventSubscription:
    return RegisterEventSubscription(
        subscription=_subscription(source, **fields),
        event_message_id=MessageId(name),
        schedule_message_id=MessageId(f"{name}:timer") if timer else None,
        occurred_at=OccurredAt(100.0),
    )


async def _do(store: ContextStore, name, data, label: str) -> tuple[str, ...]:
    return await commit(store, _COMMANDS, name, data, command_id=label)


async def _registered(tmp_path, source, *, timer: bool = False, **fields):
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await _do(
        store,
        REGISTER_EVENT_SUBSCRIPTION,
        _registration(source, timer=timer, **fields),
        "register",
    )
    return store


async def _record(store: ContextStore, name=_WATCH) -> EventSubscriptionRecord:
    held = await store.read(lambda rows: rows.get(SUBSCRIPTION, str(name)))
    assert held is not None
    return held


async def _times(store: ContextStore) -> dict[str, float]:
    """The times that are still waited for."""

    return {
        str(row.schedule_id): float(row.due_at)
        for row in await store.read(lambda rows: rows.where(SCHEDULE, "live", "1"))
    }


async def _inputs(store: ContextStore) -> list[str]:
    return [str(row.name) for row in await store.read(lambda rows: rows.all(INPUT))]


def _fire(at: float, schedule: ScheduleId = _FIRST, *, renews: bool) -> FireEventTimer:
    return FireEventTimer(
        schedule_id=schedule,
        fired_at=OccurredAt(at),
        schedule_message_id=MessageId(f"schedule-{at}"),
        event_message_id=MessageId(f"fired-{at}"),
        next_schedule_message_id=MessageId(f"next-{at}") if renews else None,
    )


async def test_a_timer_fires_at_its_time_and_keeps_its_rhythm(tmp_path) -> None:
    store = await _registered(
        tmp_path, TimerEverySource(seconds=10, max_fires=2), timer=True
    )
    assert await _times(store) == {_FIRST: 110.0}
    for data, match in (
        (_fire(109.0, renews=True), "is not due"),
        (_fire(113.0, renews=False), "must match its renewal"),
    ):
        await refuse(
            store,
            _COMMANDS,
            FIRE_EVENT_TIMER,
            data,
            error=CommandDecisionRefused,
            match=match,
        )
    assert await _do(store, FIRE_EVENT_TIMER, _fire(113.0, renews=True), "fire-1") == (
        "event.fired",
    )
    # The next time counts from the time it was due, not from when it fired.
    assert await _times(store) == {_SECOND: 120.0}
    # A time that fired leaves no row once the next one is waited for.
    assert len(await store.read(lambda rows: rows.all(SCHEDULE))) == 1
    await refuse(
        store,
        _COMMANDS,
        FIRE_EVENT_TIMER,
        _fire(121.0, renews=True),
        error=CommandDecisionRefused,
        match="requires a pending schedule",
    )
    await _do(store, FIRE_EVENT_TIMER, _fire(120.0, _SECOND, renews=False), "fire-2")
    assert await _times(store) == {}
    assert (await _record(store)).status is EventSubscriptionStatus.EXHAUSTED
    assert await _inputs(store) == ["event.fired", "event.fired"]
    await store.log.close()


async def test_times_missed_while_the_host_was_down_are_told_once(tmp_path) -> None:
    store = await _registered(
        tmp_path, TimerEverySource(seconds=10), timer=True, action=_ACTION
    )

    def missed(at: float, schedule: ScheduleId = _FIRST) -> RecordMissedEventTimer:
        return RecordMissedEventTimer(
            schedule_id=schedule,
            observed_at=OccurredAt(at),
            missed_message_id=MessageId(f"missed-{at}"),
            schedule_message_id=MessageId(f"cancelled-{at}"),
            next_schedule_message_id=MessageId(f"next-{at}"),
        )

    await refuse(
        store,
        _COMMANDS,
        RECORD_MISSED_EVENT_TIMER,
        missed(105.0),
        error=CommandDecisionRefused,
        match="is not due",
    )
    assert await _do(store, RECORD_MISSED_EVENT_TIMER, missed(135.0), "missed") == (
        "event.timer_missed",
        "schedule.cancelled",
        "schedule.registered",
    )
    record = await _record(store)
    assert (record.fire_count, record.missed_count) == (0, 3)
    assert list((await _times(store)).values()) == [140.0]
    # The owner is told whatever the subscription does, and nothing ran.
    (told,) = await store.read(lambda rows: rows.all(INPUT))
    fact = EventTimerMissed.model_validate(told.body)
    assert (fact.missed_count, fact.next_due_at) == (3, 140.0)
    assert not await store.read(lambda rows: rows.all(PENDING_FIRING))
    await refuse(
        store,
        _COMMANDS,
        RECORD_MISSED_EVENT_TIMER,
        missed(136.0),
        error=CommandDecisionRefused,
        match="require a pending schedule",
    )
    await store.log.close()


async def test_a_one_time_timer_that_was_missed_is_over(tmp_path) -> None:
    store = await _registered(tmp_path, TimerAtSource(fire_at=110.0), timer=True)
    await _do(
        store,
        RECORD_MISSED_EVENT_TIMER,
        RecordMissedEventTimer(
            schedule_id=_FIRST,
            observed_at=OccurredAt(500.0),
            missed_message_id=MessageId("missed"),
            schedule_message_id=MessageId("cancelled"),
            next_schedule_message_id=None,
        ),
        "missed",
    )
    assert await _times(store) == {}
    assert (await _record(store)).status is EventSubscriptionStatus.EXHAUSTED
    await store.log.close()


def _webhook(endpoint: str = "hook") -> WebhookEventValue:
    return WebhookEventValue(
        endpoint_id=endpoint,
        event_name="push",
        headers=(),
        payload={"branch": "main"},
        occurred_at=OccurredAt(101.0),
    )


def _arrived(name: str, value: WebhookEventValue) -> RecordExternalEventFire:
    return RecordExternalEventFire(
        subscription_id=_WATCH,
        source=value,
        event_message_id=MessageId(name),
        occurred_at=OccurredAt(101.0),
    )


async def test_a_firing_waits_for_its_code_until_it_is_submitted(tmp_path) -> None:
    store = await _registered(
        tmp_path, WebhookEventSource(endpoint_id="hook"), action=_ACTION
    )
    await refuse(
        store,
        _COMMANDS,
        RECORD_EXTERNAL_EVENT_FIRE,
        _arrived("elsewhere", _webhook("other")),
        error=CommandDecisionRefused,
        match="endpoint does not match",
    )
    for name in ("one", "two"):
        assert await _do(
            store, RECORD_EXTERNAL_EVENT_FIRE, _arrived(name, _webhook()), name
        ) == ("event.fired",)
    # Its function is told of the firing, so the model is not.
    assert await _inputs(store) == []
    first, second = await store.read(dispatchable_firings)
    submission = CodeRunSubmission(
        code_run_id=first.code_run_ids[0],
        context_id=CONTEXT,
        canonical_code="pass",
        inputs=CodeRuntimePreparation(args=encoded_python_value({})),
        subscription_id=_WATCH,
    )
    await store.step(lambda tx: take_pending_firing(tx, submission))
    assert await store.read(dispatchable_firings) == (second,)

    # Held, it keeps the firing and starts nothing; resumed, it goes on.
    await store.step(
        lambda tx: hold_subscription(
            tx, _WATCH, reason=SubscriptionHoldReason.CONSECUTIVE_FAILURES
        )
    )
    assert await store.read(dispatchable_firings) == ()
    resume = ResumeEventSubscription(
        subscription_id=_WATCH,
        event_message_id=MessageId("resumed"),
        schedule_message_id=None,
        occurred_at=OccurredAt(102.0),
    )
    await _do(store, RESUME_EVENT_SUBSCRIPTION, resume, "resume")
    assert await store.read(dispatchable_firings) == (second,)
    await refuse(
        store,
        _COMMANDS,
        RESUME_EVENT_SUBSCRIPTION,
        resume,
        error=CommandDecisionRefused,
        match="is not paused",
    )

    cancel = CancelEventSubscription(
        subscription_id=_WATCH,
        event_message_id=MessageId("cancelled"),
        schedule_message_id=None,
        occurred_at=OccurredAt(103.0),
    )
    await _do(store, CANCEL_EVENT_SUBSCRIPTION, cancel, "cancel")
    assert not await store.read(lambda rows: rows.all(PENDING_FIRING))
    for name, data, match in (
        (CANCEL_EVENT_SUBSCRIPTION, cancel, "was already cancelled"),
        (RECORD_EXTERNAL_EVENT_FIRE, _arrived("late", _webhook()), "was cancelled"),
    ):
        await refuse(
            store,
            _COMMANDS,
            name,
            data,
            error=CommandDecisionRefused,
            match=match,
        )
    await store.log.close()


async def test_an_updated_timer_waits_for_its_new_time_only(tmp_path) -> None:
    store = await _registered(tmp_path, TimerEverySource(seconds=10), timer=True)

    def update(cancels: str | None) -> UpdateEventSubscription:
        return UpdateEventSubscription(
            subscription=_subscription(TimerEverySource(seconds=60)),
            event_message_id=MessageId("updated"),
            cancel_schedule_message_id=None if cancels is None else MessageId(cancels),
            register_schedule_message_id=MessageId("armed"),
            occurred_at=OccurredAt(105.0),
        )

    await refuse(
        store,
        _COMMANDS,
        UPDATE_EVENT_SUBSCRIPTION,
        update(None),
        error=CommandDecisionRefused,
        match="requires pending timer cancellation",
    )
    assert await _do(
        store, UPDATE_EVENT_SUBSCRIPTION, update("disarmed"), "update"
    ) == (
        "event.subscription_updated",
        "schedule.cancelled",
        "schedule.registered",
    )
    ((schedule_id, due),) = (await _times(store)).items()
    assert due == 165.0

    # A pause does not shift the rhythm.
    await store.step(
        lambda tx: hold_subscription(
            tx, _WATCH, reason=SubscriptionHoldReason.CONSECUTIVE_FAILURES
        )
    )
    assert await _times(store) == {}
    await _do(
        store,
        RESUME_EVENT_SUBSCRIPTION,
        ResumeEventSubscription(
            subscription_id=_WATCH,
            event_message_id=MessageId("resumed"),
            schedule_message_id=MessageId("rearmed"),
            occurred_at=OccurredAt(200.0),
        ),
        "resume",
    )
    ((resumed_id, due),) = (await _times(store)).items()
    assert due == 225.0
    assert resumed_id != schedule_id

    drop = CancelSchedule(
        schedule_id=ScheduleId(resumed_id),
        reason=ScheduleCancelReason.REQUESTED,
        message_id=MessageId("dropped"),
        occurred_at=OccurredAt(201.0),
    )
    await _do(store, CANCEL_SCHEDULE, drop, "drop")
    held = await store.read(lambda rows: rows.get(SCHEDULE, resumed_id))
    assert held is not None
    assert held.phase is SchedulePhase.CANCELLED
    await refuse(
        store,
        _COMMANDS,
        CANCEL_SCHEDULE,
        drop,
        error=ContextCommandRefused,
        match="Only a pending schedule",
    )
    await store.log.close()


async def test_a_subscription_of_a_closed_context_is_closed_at_once(tmp_path) -> None:
    store = await _registered(tmp_path, TimerAtSource(fire_at=110.0), timer=True)
    await refuse(
        store,
        _COMMANDS,
        REGISTER_EVENT_SUBSCRIPTION,
        _registration(TimerAtSource(fire_at=110.0), timer=True),
        error=CommandDecisionRefused,
        match="requires a unique subscription id",
    )
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    late = SubscriptionId("late")
    assert await _do(
        store,
        REGISTER_EVENT_SUBSCRIPTION,
        _registration(
            TimerAtSource(fire_at=300.0), timer=True, name="late", subscription_id=late
        ),
        "late",
    ) == ("event.subscription_registered", "event.subscription_cancelled")
    assert (await _record(store, late)).cancelled
    assert list(await _times(store)) == [_FIRST]
    await store.log.close()


async def test_a_subscription_takes_a_message_before_the_model(tmp_path) -> None:
    store = await _registered(
        tmp_path, MessageEventSource(channel=str(CONVERSATION)), action=_ACTION
    )
    await commit(
        store, MESSAGE_COMMANDS, POST_MESSAGE, post("hello"), command_id="hello"
    )

    def claim(channel: str) -> ClaimMessageForSubscription:
        return ClaimMessageForSubscription(
            subscription_id=_WATCH,
            input_message_id=MessageId("hello"),
            value=MessageEventValue(
                id=MessageId("hello"),
                channel=channel,
                sender=str(PERSON),
                text="hello",
                occurred_at=OccurredAt(2.0),
            ),
            event_message_id=MessageId("fired"),
            occurred_at=OccurredAt(102.0),
            source=SOURCE,
        )

    await refuse(
        store,
        _COMMANDS,
        CLAIM_MESSAGE_FOR_SUBSCRIPTION,
        claim("elsewhere"),
        error=ContextCommandRefused,
        match="does not take this message",
    )
    await _do(store, CLAIM_MESSAGE_FOR_SUBSCRIPTION, claim(str(CONVERSATION)), "claim")
    (entry,) = await store.read(lambda rows: rows.all(INPUT))
    assert entry.claimed_by == InputClaim(
        kind=InputClaimKind.SUBSCRIPTION, consumer_id=str(_WATCH)
    )
    (firing,) = await store.read(dispatchable_firings)
    assert firing.claimed_message_id == "hello"
    await refuse(
        store,
        _COMMANDS,
        CLAIM_MESSAGE_FOR_SUBSCRIPTION,
        claim(str(CONVERSATION)),
        error=ContextCommandRefused,
        match="already been taken",
    )
    await store.log.close()


async def test_a_finished_work_item_fires_its_subscription_once(tmp_path) -> None:
    store = await _registered(
        tmp_path, WorkItemEventSource(work_item_id=WorkItemId("work-1"))
    )
    await state_facts(store, "completed", "again")
    for ended in ("completed", "again"):
        value = WorkItemEventValue(
            work_item_id=WorkItemId("work-1"),
            terminal_message_id=MessageId(ended),
            phase=WorkItemEventPhase.COMPLETED,
            occurred_at=OccurredAt(102.0),
        )
        await store.step(lambda tx, value=value: fire_for_work(tx, value))
    assert await _inputs(store) == ["event.fired"]
    assert (await _record(store)).status is EventSubscriptionStatus.EXHAUSTED
    await store.log.close()


async def test_a_failed_source_is_told_to_its_context(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    assert await _do(
        store,
        RECORD_SOURCE_FAILURE,
        RecordSourceFailure(
            owner_context_id=CONTEXT,
            source=SourceIdentity(kind=SourceKind.FILE_EVENTS),
            handling=SourceHandling.UNAVAILABLE,
            reason="The folder is gone",
            message_id=MessageId("unavailable"),
            occurred_at=OccurredAt(2.0),
        ),
        "unavailable",
    ) == ("event.source_unavailable",)
    assert await _inputs(store) == ["event.source_unavailable"]
    await store.log.close()
