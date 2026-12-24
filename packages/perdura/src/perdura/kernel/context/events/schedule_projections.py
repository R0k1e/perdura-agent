"""The times the active timers of a Context will fire at."""

from __future__ import annotations

import math
from typing import NamedTuple

from perdura.abi.plugin.events import (
    EventSubscription,
    FireOrdinal,
    RecurringTimerEventSource,
    TimerEventSource,
)
from perdura.kernel.context.events.commands import next_recurring_due, within_max_fires
from perdura.kernel.context.events.firing_rows import pending_timers
from perdura.kernel.context.events.projections import EventQueryAccess
from perdura.kernel.context.rows import SUBSCRIPTION
from perdura.kernel.context.scheduling.models import EventTimerTarget, ScheduleRecord
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, model_validator


class EventScheduleOccurrenceRecord(BaseModel, frozen=True):
    """One non-durable future occurrence projected from a pending timer."""

    event_id: str
    owner_context_id: str
    scheduled_at: float


class EventScheduleRange(BaseModel, frozen=True):
    """Validated half-open bounds for a future schedule read."""

    model_config = ConfigDict(extra="forbid")

    since: float
    until: float

    @model_validator(mode="after")
    def _require_ordered_finite_bounds(self) -> EventScheduleRange:
        if not math.isfinite(self.since) or not math.isfinite(self.until):
            raise ValueError(
                "EventScheduleRange requires finite bounds; "
                f"since={self.since!r} until={self.until!r}"
            )
        if self.until <= self.since:
            raise ValueError(
                "EventScheduleRange.until must be greater than since; "
                f"since={self.since!r} until={self.until!r}"
            )
        return self


class _ActiveTimer(NamedTuple):
    subscription: EventSubscription
    source: TimerEventSource
    schedule: ScheduleRecord
    fire_ordinal: FireOrdinal


def _active_timers(rows: RowReader) -> tuple[_ActiveTimer, ...]:
    timers: list[_ActiveTimer] = []
    for record in rows.where(SUBSCRIPTION, "live", "1"):
        subscription = record.subscription
        source = subscription.source
        if not isinstance(source, TimerEventSource):
            continue
        pending = pending_timers(rows, subscription.subscription_id)
        if len(pending) > 1:
            raise ValueError(
                "event_schedule_projections.build_context_event_schedule: "
                "subscription has multiple pending timer schedules; "
                f"subscription_id={subscription.subscription_id!r}"
            )
        for schedule in pending:
            if isinstance(schedule.target, EventTimerTarget):
                timers.append(
                    _ActiveTimer(
                        subscription, source, schedule, schedule.target.fire_ordinal
                    )
                )
    return tuple(timers)


async def build_context_event_schedule(
    access: EventQueryAccess,
    context_id: ContextId,
    *,
    since: float,
    until: float,
) -> list[EventScheduleOccurrenceRecord]:
    """Expand active pending timers into a bounded, read-only schedule view.

    The first occurrence is the canonical pending schedule. Recurrence after it
    uses the same pure helper that the runtime uses when it re-arms a timer.
    No future occurrence is recorded.
    """
    schedule_range = EventScheduleRange(since=since, until=until)
    timers = await access.read(context_id, _active_timers)
    occurrences: list[EventScheduleOccurrenceRecord] = []
    for subscription, source, schedule, first in timers:
        scheduled_at = schedule.due_at
        ordinal = first
        while scheduled_at < schedule_range.until:
            if scheduled_at >= schedule_range.since:
                occurrences.append(
                    EventScheduleOccurrenceRecord(
                        event_id=str(subscription.subscription_id),
                        owner_context_id=str(subscription.owner_context_id),
                        scheduled_at=float(scheduled_at),
                    )
                )
            if not isinstance(source, RecurringTimerEventSource):
                break
            next_ordinal = FireOrdinal(int(ordinal) + 1)
            if not within_max_fires(source, next_ordinal):
                break
            next_scheduled_at = next_recurring_due(source, scheduled_at)
            if next_scheduled_at <= scheduled_at:
                raise ValueError(
                    "event_schedule_projections.build_context_event_schedule: "
                    "recurrence did not advance; "
                    f"subscription_id={subscription.subscription_id!r} "
                    f"scheduled_at={scheduled_at!r} "
                    f"next_scheduled_at={next_scheduled_at!r}"
                )
            scheduled_at = next_scheduled_at
            ordinal = next_ordinal
    occurrences.sort(key=lambda item: (item.scheduled_at, item.event_id))
    return occurrences


__all__ = [
    "EventScheduleOccurrenceRecord",
    "EventScheduleRange",
    "build_context_event_schedule",
]
