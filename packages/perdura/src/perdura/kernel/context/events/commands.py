"""Pure event subscription Commands and atomic Message decisions."""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from perdura.abi.plugin.events import (
    FireOrdinal,
    RecurringTimerEventSource,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEventSource,
    TimerEverySource,
)
from perdura.kernel.context.events.models import (
    timer_fires_once,
)
from perdura.kernel.context.scheduling.models import (
    ScheduleId,
)
from perdura.primitive.identities import (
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
    re-armed for it with the occurrence ordinal it had.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    observed_at: OccurredAt
    missed_message_id: MessageId
    schedule_message_id: MessageId
    next_schedule_message_id: MessageId | None


def missed_timer_resumes(source: TimerEventSource) -> bool:
    """Whether a timer whose time passed unfired has a next regular time."""

    return not timer_fires_once(source)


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
        passed = int((float(observed_at) - float(first_due)) // source.seconds) + 1
        next_due = float(first_due) + passed * source.seconds
        while next_due <= float(observed_at):
            passed += 1
            next_due = float(first_due) + passed * source.seconds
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


def derive_event_schedule_id(
    subscription_id: SubscriptionId, fire_ordinal: FireOrdinal
) -> ScheduleId:
    digest = sha256(
        f"event-schedule\x00{subscription_id}\x00{fire_ordinal}".encode()
    ).hexdigest()
    return ScheduleId(digest[:32])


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
    "derive_event_schedule_id",
    "first_event_timer_due",
    "missed_timer_resumes",
    "next_recurring_due",
    "within_max_fires",
]
