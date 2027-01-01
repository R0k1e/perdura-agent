"""Pure event subscription Commands and atomic Message decisions."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FireOrdinal,
    RecurringTimerEventSource,
    ResumeEventSubscription,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEventSource,
    TimerEverySource,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    RuntimeSubscriptionNotCancellable,
    timer_fires_once,
)
from perdura.kernel.context.scheduling.models import (
    ScheduleId,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict

RECORD_MISSED_EVENT_TIMER = CommandName("event.record_missed_timer")


class RecordMissedEventTimer(BaseModel):
    """Command: a due timer occurrence came due while the Host was stopped or
    the machine slept; record the missed occurrences instead of firing them.

    ``observed_at`` is when the schedule executor found it. Every occurrence
    due by then is missed, and a subscription with a next regular time is
    left waiting for it with the occurrence ordinal it had.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    observed_at: OccurredAt
    missed_message_id: MessageId


def _first_after(due: float, seconds: float, at: float) -> tuple[int, float]:
    """How many times of an interval, from `due` on, have passed, and the next one.

    It is counted, not walked: a short interval has millions of times in a year.
    """

    passed = max(0, int((at - due) // seconds) + 1)
    # The division rounds, so it can be one off at a time that is just now.
    while passed and due + (passed - 1) * seconds > at:
        passed -= 1
    while due + passed * seconds <= at:
        passed += 1
    return passed, due + passed * seconds


def _missed_occurrences(
    source: TimerEventSource,
    first_due: OccurredAt,
    observed_at: OccurredAt,
    fire_count: int,
) -> tuple[int, OccurredAt, OccurredAt | None]:
    """The missed count, the last missed instant and the next regular time.

    Only occurrences the subscription would still have fired count: a counted
    subscription misses at most its remaining firings. The next regular time
    is the first one after ``observed_at``.
    """

    if not isinstance(source, RecurringTimerEventSource) or timer_fires_once(source):
        return 1, first_due, None
    remaining = None if source.max_fires is None else source.max_fires - fire_count
    if isinstance(source, TimerEverySource):
        passed, next_due = _first_after(
            float(first_due), source.seconds, float(observed_at)
        )
        count = passed if remaining is None else min(passed, remaining)
        last = float(first_due) + (count - 1) * source.seconds
        return count, OccurredAt(last), OccurredAt(next_due)
    count = 1
    last = first_due
    upcoming = next_recurring_due(source, first_due)
    while upcoming <= observed_at and (remaining is None or count < remaining):
        count += 1
        last = upcoming
        upcoming = next_recurring_due(source, upcoming)
    if upcoming <= observed_at:
        upcoming = next_recurring_due(source, observed_at)
    return count, last, upcoming


def first_event_timer_due(
    source: TimerEventSource, registered_at: OccurredAt
) -> OccurredAt:
    """Return the canonical initial due time for an Event timer source.

    Registration operations call this before submitting a Command so an
    impossible cron expression is refused at the operation boundary instead
    of failing the Context Actor while it decides the Command.
    """

    if isinstance(source, TimerAtSource):
        return OccurredAt(source.fire_at)
    if isinstance(source, TimerEverySource):
        # Covers both the bounded one-shot case (`max_fires=1`, formerly
        # `TimerAfterSource`) and the recurring case with the one formula.
        return OccurredAt(float(registered_at) + source.seconds)
    return _next_cron_due(source, registered_at, first=True)


def resumed_timer_due(
    record: EventSubscriptionRecord, at: OccurredAt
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
    due = float(at if record.due_at is None else record.due_at)
    return OccurredAt(_first_after(due, source.seconds, float(at))[1])


def cancel_subscription_command(
    command_id: CommandId, subscription_id: SubscriptionId, at: OccurredAt
) -> Command:
    return Command(
        command_id=command_id,
        name=CANCEL_EVENT_SUBSCRIPTION,
        data=CancelEventSubscription(
            subscription_id=subscription_id,
            event_message_id=derive_message_id(command_id, 0),
            occurred_at=at,
        ),
    )


def ended_before_cancel(record: EventSubscriptionRecord | StoredRowInvalid) -> bool:
    """Whether the cancel of an Agent finds this subscription over already.

    A damaged one is not over: its cancel removes it. One the runtime set up is
    refused.
    """

    if isinstance(record, StoredRowInvalid):
        return False
    if record.subscription.origin is EventSubscriptionOrigin.RUNTIME:
        raise RuntimeSubscriptionNotCancellable(record.subscription.subscription_id)
    return record.status not in {
        EventSubscriptionStatus.ACTIVE,
        EventSubscriptionStatus.PAUSED,
    }


def resume_subscription_command(
    command_id: CommandId, subscription_id: SubscriptionId, at: OccurredAt
) -> Command:
    return Command(
        command_id=command_id,
        name=RESUME_EVENT_SUBSCRIPTION,
        data=ResumeEventSubscription(
            subscription_id=subscription_id,
            event_message_id=derive_message_id(command_id, 0),
            occurred_at=at,
        ),
    )


def next_recurring_due(
    source: RecurringTimerEventSource, prior_due: OccurredAt
) -> OccurredAt:
    if isinstance(source, TimerCronSource):
        return _next_cron_due(source, prior_due, first=False)
    return OccurredAt(float(prior_due) + source.seconds)


def _next_cron_due(
    source: TimerCronSource, prior_due: OccurredAt, *, first: bool
) -> OccurredAt:
    timezone = (
        ZoneInfo(source.timezone_name) if source.timezone_name else ZoneInfo("UTC")
    )
    trigger = CronTrigger.from_crontab(source.cron_expr, timezone=timezone)
    anchor = datetime.fromtimestamp(float(prior_due), tz=timezone)
    next_fire = trigger.get_next_fire_time(None if first else anchor, anchor)
    if next_fire is None:
        raise ValueError(
            "event_commands._next_cron_due: cron expression names no next fire "
            f"time; cron_expr={source.cron_expr!r} "
            f"timezone_name={source.timezone_name!r} anchor={anchor.isoformat()}"
        )
    return OccurredAt(next_fire.timestamp())


def within_max_fires(
    source: RecurringTimerEventSource, next_ordinal: FireOrdinal
) -> bool:
    return source.max_fires is None or int(next_ordinal) <= source.max_fires


__all__ = [
    "RECORD_MISSED_EVENT_TIMER",
    "RecordMissedEventTimer",
    "cancel_subscription_command",
    "ended_before_cancel",
    "first_event_timer_due",
    "next_recurring_due",
    "resume_subscription_command",
    "resumed_timer_due",
    "within_max_fires",
]
