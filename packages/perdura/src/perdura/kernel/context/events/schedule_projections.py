"""The times the active timers of a Context will fire at."""

from __future__ import annotations

import math

from perdura.abi.plugin.events import (
    FireOrdinal,
    RecurringTimerEventSource,
)
from perdura.kernel.context.events.commands import next_recurring_due, within_max_fires
from perdura.kernel.context.events.projections import EventQueryAccess
from perdura.kernel.context.rows import SUBSCRIPTION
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


async def build_context_event_schedule(
    access: EventQueryAccess,
    context_id: ContextId,
    *,
    since: float,
    until: float,
) -> list[EventScheduleOccurrenceRecord]:
    """Expand active pending timers into a bounded, read-only schedule view.

    The first occurrence is the time the timer waits for. Recurrence after it
    uses the same pure helper that the runtime uses when it re-arms a timer.
    No future occurrence is recorded.
    """
    schedule_range = EventScheduleRange(since=since, until=until)
    records = await access.read(
        context_id, lambda rows: tuple(rows.where(SUBSCRIPTION, "live", "1"))
    )
    occurrences: list[EventScheduleOccurrenceRecord] = []
    for record in records:
        subscription, source = record.subscription, record.subscription.source
        if (scheduled_at := record.waits_until) is None:
            continue
        ordinal = FireOrdinal(record.fire_count + 1)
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
