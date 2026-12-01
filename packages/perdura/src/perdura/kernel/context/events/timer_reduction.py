"""Apply a timer arm or occurrence from its owning Event fact."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.abi.plugin.events import (
    FireOrdinal,
    RecurringTimerEventSource,
    SubscriptionId,
    TimerCronSource,
    TimerEventSource,
    TimerEventValue,
)
from perdura.kernel.context.events.commands import (
    derive_event_schedule_id,
    first_event_timer_due,
    next_recurring_due,
    within_max_fires,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventState,
    EventSubscriptionRegistered,
)
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    ScheduleFired,
    SchedulePurpose,
    ScheduleRegistered,
    ScheduleState,
)
from perdura.kernel.context.scheduling.reducer import (
    reduce_schedule_fired,
    reduce_schedule_registered,
)
from perdura.primitive.identities import OccurredAt


def reduce_event_timer(
    schedules: ScheduleState, events: EventState, message: Message
) -> ScheduleState:
    payload = message.data
    if isinstance(payload, EventSubscriptionRegistered):
        source = payload.subscription.source
        if payload.timer_armed:
            if not isinstance(source, TimerEventSource):
                raise ValueError("Only a timer subscription can arm a schedule")
            due = _timer_due(source, message.meta.at, payload.timer_due_at)
            return _arm(
                schedules, payload.subscription.subscription_id, FireOrdinal(1), due
            )
        if payload.timer_due_at is not None:
            raise ValueError("A timer due time requires an armed schedule")
    if isinstance(payload, EventFired):
        value = payload.source
        if isinstance(value, TimerEventValue):
            return _apply_fire(schedules, events, payload, value, message.meta.at)
        if payload.timer_due_at is not None:
            raise ValueError("A timer renewal requires a timer occurrence")
    return schedules


def _apply_fire(
    schedules: ScheduleState,
    events: EventState,
    payload: EventFired,
    value: TimerEventValue,
    occurred_at: OccurredAt,
) -> ScheduleState:
    record = events.require(payload.subscription_id)
    source = record.subscription.source
    schedule = schedules.require(value.schedule_id)
    if (
        not isinstance(source, TimerEventSource)
        or schedule.target
        != EventTimerTarget(
            subscription_id=payload.subscription_id, fire_ordinal=value.fire_ordinal
        )
        or value.fire_ordinal != record.fire_count + 1
        or value.fired_at != occurred_at
    ):
        raise ValueError("Timer occurrence must match its pending schedule and ordinal")
    fired = reduce_schedule_fired(
        schedules, ScheduleFired(schedule_id=value.schedule_id, fired_at=occurred_at)
    )
    next_ordinal = FireOrdinal(value.fire_ordinal + 1)
    if isinstance(source, RecurringTimerEventSource) and within_max_fires(
        source, next_ordinal
    ):
        due = _timer_due(source, schedule.due_at, payload.timer_due_at, renewal=True)
        if due <= schedule.due_at:
            raise ValueError("A timer renewal must advance its due time")
        return _arm(fired, payload.subscription_id, next_ordinal, due)
    if payload.timer_due_at is not None:
        raise ValueError("A terminal timer occurrence cannot renew its schedule")
    return fired


def _timer_due(
    source: TimerEventSource,
    anchor: OccurredAt,
    cron_due: OccurredAt | None,
    *,
    renewal: bool = False,
) -> OccurredAt:
    if isinstance(source, TimerCronSource):
        if cron_due is None:
            raise ValueError("A cron arm requires its recorded due time")
        return cron_due
    if cron_due is not None:
        raise ValueError("Only a cron arm carries an explicit due time")
    if renewal and isinstance(source, RecurringTimerEventSource):
        return next_recurring_due(source, anchor)
    return first_event_timer_due(source, anchor)


def _arm(
    schedules: ScheduleState,
    subscription_id: SubscriptionId,
    ordinal: FireOrdinal,
    due_at: OccurredAt,
) -> ScheduleState:
    return reduce_schedule_registered(
        schedules,
        ScheduleRegistered(
            schedule_id=derive_event_schedule_id(subscription_id, ordinal),
            purpose=SchedulePurpose.EVENT_TIMER,
            due_at=due_at,
            target=EventTimerTarget(
                subscription_id=subscription_id, fire_ordinal=ordinal
            ),
        ),
    )
