"""Read-only future timer schedules projected from canonical Job state."""

from __future__ import annotations

import math

from perdura.abi.plugin.events import (
    EventSubscriptionStatus,
    FireOrdinal,
    RecurringTimerEventSource,
    TimerEventSource,
)
from perdura.kernel.context.events.commands import next_recurring_due, within_max_fires
from perdura.kernel.context.events.projections import EventQueryAccess
from perdura.kernel.context.scheduling.models import EventTimerTarget, SchedulePhase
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

    The first occurrence is the canonical pending schedule. Recurrence after it
    uses the same pure helper that the runtime uses when it re-arms a timer.
    No future occurrence is appended to JobState or the MessageLog.
    """
    schedule_range = EventScheduleRange(since=since, until=until)
    state = await access.context_snapshot(context_id)
    occurrences: list[EventScheduleOccurrenceRecord] = []
    for record in state.events.subscriptions:
        subscription = record.subscription
        if record.status is not EventSubscriptionStatus.ACTIVE:
            continue
        source = subscription.source
        if not isinstance(source, TimerEventSource):
            continue
        pending = tuple(
            schedule
            for schedule in state.schedules.schedules
            if schedule.phase is SchedulePhase.PENDING
            and isinstance(schedule.target, EventTimerTarget)
            and schedule.target.subscription_id == subscription.subscription_id
        )
        if len(pending) > 1:
            raise ValueError(
                "event_schedule_projections.build_context_event_schedule: "
                "subscription has multiple pending timer schedules; "
                f"subscription_id={subscription.subscription_id!r}"
            )
        if not pending:
            continue
        schedule = pending[0]
        if not isinstance(schedule.target, EventTimerTarget):
            raise ValueError(
                "event_schedule_projections.build_context_event_schedule: pending "
                "schedule target is not an EventTimerTarget; "
                f"schedule_id={schedule.schedule_id!r}"
            )
        scheduled_at = schedule.due_at
        ordinal = schedule.target.fire_ordinal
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
