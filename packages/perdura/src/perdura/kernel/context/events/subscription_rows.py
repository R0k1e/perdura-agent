"""Register, change, end and resume a subscription, and tell of its source.

A timer subscription waits for one time, which is a schedule row of its own.
The Command that changes the subscription replaces that row, so the Host never
finds a time whose subscription no longer wants it. A time that passed while
the Host was down is never fired late: it is reported once, and the timer
waits for its next regular time.
"""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    REGISTER_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    UPDATE_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventSubscriptionStatus,
    FireOrdinal,
    MessageEventSource,
    RecurringTimerEventSource,
    RegisterEventSubscription,
    ResumeEventSubscription,
    TimerCronSource,
    TimerEventSource,
    UpdateEventSubscription,
    WorkItemEventSource,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.commands import (
    RECORD_MISSED_EVENT_TIMER,
    RecordMissedEventTimer,
    _missed_occurrences,
    derive_event_schedule_id,
    first_event_timer_due,
    missed_timer_resumes,
    next_recurring_due,
    within_max_fires,
)
from perdura.kernel.context.events.firing_rows import (
    arm_timer,
    disarm,
    drop_unowned_firings,
    due_timer,
    event_source,
    pending_timers,
    subscription_row,
)
from perdura.kernel.context.events.messages import (
    EVENT_SUBSCRIPTION_CANCELLED,
    EVENT_SUBSCRIPTION_REGISTERED,
    EVENT_SUBSCRIPTION_RESUMED,
    EVENT_SUBSCRIPTION_UPDATED,
    EVENT_TIMER_MISSED,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionCancelled,
    EventSubscriptionRecord,
    EventSubscriptionRegistered,
    EventSubscriptionResumed,
    EventSubscriptionUpdated,
    EventTimerMissed,
)
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    decide_record_source_failure,
)
from perdura.kernel.context.inference_commands import next_number
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    SCHEDULE,
    SUBSCRIPTION,
    ContextTransaction,
)
from perdura.kernel.context.scheduling.definitions import CANCEL_SCHEDULE
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    EventTimerTarget,
    ScheduleCancelled,
    ScheduleCancelReason,
    SchedulePhase,
    ScheduleRecord,
    ScheduleRegistered,
)
from perdura.kernel.inbox.claims import receive_own_fact
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    ScheduleId,
)
from pydantic import BaseModel

_SCHEDULE_SOURCE = event_source().model_copy(
    update={"component_id": RuntimeComponentId("actor:job:schedule")}
)


def _state(
    tx: ContextTransaction,
    message_id: MessageId,
    name: MessageName,
    fact: BaseModel,
    at: OccurredAt,
    *,
    caused_by: MessageId | None = None,
) -> None:
    tx.fact(message_id, name, fact, at=at, source=event_source(), caused_by=caused_by)


def _id(domain: str, *parts: str) -> str:
    return sha256("\x00".join((domain, *parts)).encode()).hexdigest()[:32]


def _cancel_timer(
    tx: ContextTransaction,
    schedule: ScheduleRecord,
    reason: ScheduleCancelReason,
    message_id: MessageId,
    *,
    at: OccurredAt,
    caused_by: MessageId,
) -> None:
    disarm(tx, schedule, reason)
    _state(
        tx,
        message_id,
        SCHEDULE_CANCELLED,
        ScheduleCancelled(schedule_id=schedule.schedule_id, reason=reason),
        at,
        caused_by=caused_by,
    )


def _register_timer(
    tx: ContextTransaction,
    schedule_id: str,
    due_at: OccurredAt,
    target: EventTimerTarget,
    message_id: MessageId,
    *,
    at: OccurredAt,
    caused_by: MessageId,
) -> None:
    schedule = arm_timer(tx, ScheduleId(schedule_id), due_at, target)
    _state(
        tx,
        message_id,
        SCHEDULE_REGISTERED,
        ScheduleRegistered(
            schedule_id=schedule.schedule_id,
            purpose=schedule.purpose,
            due_at=due_at,
            target=target,
        ),
        at,
        caused_by=caused_by,
    )


def register_subscription(
    tx: ContextTransaction, data: RegisterEventSubscription
) -> None:
    """Register a subscription; one whose owner has ended is closed at once.

    A closed Context has nobody to deliver a firing to. A registration that
    was under way when it closed is recorded and cancelled together, and its
    timer waits for no time.
    """

    context, subscription = tx.context, data.subscription
    subscription_id, source = subscription.subscription_id, subscription.source
    if subscription.owner_context_id != context.context_id:
        raise ValueError("Event subscription belongs to another Context")
    if tx.get(SUBSCRIPTION, str(subscription_id)) is not None:
        raise ValueError(
            "event registration requires a unique subscription id; "
            f"subscription_id={subscription_id!r}"
        )
    ended = context.lifecycle is ContextLifecycle.CLOSED
    due = (
        first_event_timer_due(source, data.occurred_at)
        if not ended and isinstance(source, TimerEventSource)
        else None
    )
    if not ended and (due is None) != (data.schedule_message_id is None):
        raise ValueError("event registration schedule reservation must match its timer")
    tx.put(
        EventSubscriptionRecord(
            subscription=subscription,
            registered_message_id=data.event_message_id,
            code_goal_revision=data.code_goal_revision,
            cancelled=ended,
        )
    )
    if due is not None:
        first = FireOrdinal(1)
        arm_timer(
            tx,
            derive_event_schedule_id(subscription_id, first),
            due,
            EventTimerTarget(subscription_id=subscription_id, fire_ordinal=first),
        )
    _state(
        tx,
        data.event_message_id,
        EVENT_SUBSCRIPTION_REGISTERED,
        EventSubscriptionRegistered(
            subscription=subscription,
            code_goal_revision=data.code_goal_revision,
            timer_armed=due is not None,
            timer_due_at=due if isinstance(source, TimerCronSource) else None,
        ),
        data.occurred_at,
    )
    if ended:
        _state(
            tx,
            MessageId(_id("event-owner-ended-cancellation", data.event_message_id)),
            EVENT_SUBSCRIPTION_CANCELLED,
            EventSubscriptionCancelled(subscription_id=subscription_id),
            data.occurred_at,
            caused_by=data.event_message_id,
        )


def update_subscription(tx: ContextTransaction, data: UpdateEventSubscription) -> None:
    """Replace what a subscription watches and does; its firings still count."""

    subscription = data.subscription
    subscription_id, source = subscription.subscription_id, subscription.source
    record = subscription_row(tx, subscription_id)
    sources = (record.subscription.source, source)
    if any(isinstance(item, WorkItemEventSource) for item in sources):
        raise ValueError("WorkItem subscriptions use their original registration")
    if any(isinstance(item, MessageEventSource) for item in sources):
        raise ValueError("Message subscriptions use their original registration")
    if record.cancelled:
        raise ValueError(
            "event_commands.decide_update_event_subscription: subscription "
            f"was cancelled; subscription_id={subscription_id!r}"
        )
    pending = pending_timers(tx, subscription_id)
    tx.put(record.model_copy(update={"subscription": subscription}))
    _state(
        tx,
        data.event_message_id,
        EVENT_SUBSCRIPTION_UPDATED,
        EventSubscriptionUpdated(subscription=subscription),
        data.occurred_at,
    )
    if pending:
        if data.cancel_schedule_message_id is None:
            raise ValueError("event update requires pending timer cancellation")
        _cancel_timer(
            tx,
            pending[0],
            ScheduleCancelReason.REPLACED,
            data.cancel_schedule_message_id,
            at=data.occurred_at,
            caused_by=data.event_message_id,
        )
    elif data.cancel_schedule_message_id is not None:
        raise ValueError("event update has no pending timer schedule to cancel")
    if isinstance(source, TimerEventSource):
        if data.register_schedule_message_id is None:
            raise ValueError("timer event update requires schedule registration")
        _register_timer(
            tx,
            _id("event-update-schedule", subscription_id, data.event_message_id),
            first_event_timer_due(source, data.occurred_at),
            EventTimerTarget(
                subscription_id=subscription_id,
                fire_ordinal=FireOrdinal(record.fire_count + 1),
            ),
            data.register_schedule_message_id,
            at=data.occurred_at,
            caused_by=data.event_message_id,
        )
    elif data.register_schedule_message_id is not None:
        raise ValueError("non-timer event update cannot register a schedule")
    drop_unowned_firings(tx)


def cancel_subscription(tx: ContextTransaction, data: CancelEventSubscription) -> None:
    """End a subscription, the time it waits for, and its firings not yet run."""

    record = subscription_row(tx, data.subscription_id)
    if record.cancelled:
        raise ValueError(
            "event_commands.decide_cancel_event_subscription: subscription "
            f"was already cancelled; subscription_id={data.subscription_id!r}"
        )
    pending = pending_timers(tx, data.subscription_id)
    tx.put(record.model_copy(update={"cancelled": True}))
    _state(
        tx,
        data.event_message_id,
        EVENT_SUBSCRIPTION_CANCELLED,
        EventSubscriptionCancelled(subscription_id=data.subscription_id),
        data.occurred_at,
    )
    # The last firing of a timer may have committed since the caller read it;
    # then no time is left to cancel.
    if pending:
        if data.schedule_message_id is None:
            raise ValueError("timer cancellation requires schedule_message_id")
        _cancel_timer(
            tx,
            pending[0],
            ScheduleCancelReason.OWNER_CANCELLED,
            data.schedule_message_id,
            at=data.occurred_at,
            caused_by=data.event_message_id,
        )
    drop_unowned_firings(tx)


def resume_subscription(tx: ContextTransaction, data: ResumeEventSubscription) -> None:
    """Let a paused subscription fire again, a timer from its next regular time."""

    record = subscription_row(tx, data.subscription_id)
    if record.status is not EventSubscriptionStatus.PAUSED:
        raise ValueError(
            "event_commands.decide_resume_event_subscription: subscription is "
            f"not paused; subscription_id={data.subscription_id!r} "
            f"status={record.status.value!r}"
        )
    if pending_timers(tx, data.subscription_id):
        raise ValueError("a paused subscription holds no pending timer schedule")
    due = resumed_timer_due(tx, record, data.occurred_at)
    if (due is None) != (data.schedule_message_id is None):
        raise ValueError("resume schedule reservation must match its next time")
    counts_from = next_number(tx, CODE_RUN_RECORD, lambda row: row.seq)
    tx.put(record.model_copy(update={"hold": None, "counts_from": counts_from}))
    _state(
        tx,
        data.event_message_id,
        EVENT_SUBSCRIPTION_RESUMED,
        EventSubscriptionResumed(subscription_id=data.subscription_id),
        data.occurred_at,
    )
    if due is not None and data.schedule_message_id is not None:
        _register_timer(
            tx,
            _id("event-resume-schedule", data.subscription_id, data.event_message_id),
            due,
            EventTimerTarget(
                subscription_id=data.subscription_id,
                fire_ordinal=FireOrdinal(record.fire_count + 1),
            ),
            data.schedule_message_id,
            at=data.occurred_at,
            caused_by=data.event_message_id,
        )


def resumed_timer_due(
    rows: RowReader, record: EventSubscriptionRecord, at: OccurredAt
) -> OccurredAt | None:
    """The next regular time of a resumed timer, None if it has none left.

    An interval counts on from the last time it was scheduled for, so a pause
    does not shift its rhythm.
    """

    source = record.subscription.source
    if not isinstance(source, RecurringTimerEventSource) or not within_max_fires(
        source, FireOrdinal(record.fire_count + 1)
    ):
        return None
    if isinstance(source, TimerCronSource):
        return next_recurring_due(source, at)
    scheduled = rows.where(
        SCHEDULE, "subscription", str(record.subscription.subscription_id)
    )
    due = max((float(item.due_at) for item in scheduled), default=float(at))
    while due <= float(at):
        due += source.seconds
    return OccurredAt(due)


def record_missed_timer(tx: ContextTransaction, data: RecordMissedEventTimer) -> None:
    """Report the times that passed with nobody to fire them, once.

    None of them fires or uses a count. The owner is told whatever the
    subscription does, since no code ran to report anything.
    """

    schedule, target, record = due_timer(
        tx, data.schedule_id, data.observed_at, needs="missed timer firings require"
    )
    if record.status is not EventSubscriptionStatus.ACTIVE:
        raise ValueError(
            "event_commands.decide_record_missed_event_timer: subscription is "
            f"not active; subscription_id={target.subscription_id!r}"
        )
    source = record.subscription.source
    if not isinstance(source, TimerEventSource):
        raise ValueError("event timer target points to a non-timer subscription")
    if target.fire_ordinal != record.fire_count + 1:
        raise ValueError("missed timer firings must hold the next ordinal")
    if missed_timer_resumes(source) != (data.next_schedule_message_id is not None):
        raise ValueError("missed timer reservation must match its next regular time")
    count, last, next_due = _missed_occurrences(
        source, schedule.due_at, data.observed_at, record.fire_count
    )
    owner = record.subscription.owner_context_id
    tx.put(record.model_copy(update={"missed_count": record.missed_count + count}))
    _state(
        tx,
        data.missed_message_id,
        EVENT_TIMER_MISSED,
        EventTimerMissed(
            subscription_id=target.subscription_id,
            owner_context_id=owner,
            schedule_id=schedule.schedule_id,
            missed_count=count,
            first_missed_at=schedule.due_at,
            last_missed_at=last,
            next_due_at=next_due,
        ),
        data.observed_at,
    )
    if owner == tx.context.context_id:
        receive_own_fact(tx)
    _cancel_timer(
        tx,
        schedule,
        ScheduleCancelReason.MISSED,
        data.schedule_message_id,
        at=data.observed_at,
        caused_by=data.missed_message_id,
    )
    if next_due is not None and data.next_schedule_message_id is not None:
        _register_timer(
            tx,
            _id(
                "event-missed-schedule", target.subscription_id, data.missed_message_id
            ),
            next_due,
            target,
            data.next_schedule_message_id,
            at=data.observed_at,
            caused_by=data.missed_message_id,
        )


def cancel_schedule(tx: ContextTransaction, data: CancelSchedule) -> None:
    """Cancel one pending time by its id."""

    schedule = tx.get(SCHEDULE, str(data.schedule_id))
    if (
        data.message_id is None
        or data.occurred_at is None
        or schedule is None
        or schedule.phase is not SchedulePhase.PENDING
    ):
        raise ContextCommandRefused("Only a pending schedule can be cancelled")
    disarm(tx, schedule, data.reason)
    tx.fact(
        data.message_id,
        SCHEDULE_CANCELLED,
        ScheduleCancelled(schedule_id=data.schedule_id, reason=data.reason),
        at=data.occurred_at,
        source=_SCHEDULE_SOURCE,
    )


def record_source_failure(tx: ContextTransaction, data: RecordSourceFailure) -> None:
    """Tell the Context that a source refused an item, failed, or works again."""

    (message,) = decide_record_source_failure(data)
    tx.append(message)
    if data.owner_context_id == tx.context.context_id:
        receive_own_fact(tx)


SUBSCRIPTION_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    REGISTER_EVENT_SUBSCRIPTION: row_command(
        RegisterEventSubscription, register_subscription
    ),
    UPDATE_EVENT_SUBSCRIPTION: row_command(
        UpdateEventSubscription, update_subscription
    ),
    CANCEL_EVENT_SUBSCRIPTION: row_command(
        CancelEventSubscription, cancel_subscription
    ),
    RESUME_EVENT_SUBSCRIPTION: row_command(
        ResumeEventSubscription, resume_subscription
    ),
    RECORD_MISSED_EVENT_TIMER: row_command(RecordMissedEventTimer, record_missed_timer),
    CANCEL_SCHEDULE: row_command(CancelSchedule, cancel_schedule),
    RECORD_SOURCE_FAILURE: row_command(RecordSourceFailure, record_source_failure),
}


__all__ = ["SUBSCRIPTION_COMMANDS"]
