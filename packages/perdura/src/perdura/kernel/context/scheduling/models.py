"""The facts released builds wrote about the schedule of a timer.

A timer's next time is in the row of its subscription now; these are only read.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal, Self

from perdura.abi.plugin.events import FireOrdinal, SubscriptionId
from perdura.primitive.identities import (
    OccurredAt,
    ScheduleId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    model_validator,
)


class SchedulePurpose(StrEnum):
    EVENT_TIMER = "event_timer"


class ScheduleCancelReason(StrEnum):
    REQUESTED = "requested"
    OWNER_CANCELLED = "owner_cancelled"
    REPLACED = "replaced"
    # A timer occurrence whose time passed while the Host was stopped or the
    # machine slept: it is not run late, and its owner is told instead.
    MISSED = "missed"


class EventTimerTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    purpose: Literal[SchedulePurpose.EVENT_TIMER] = SchedulePurpose.EVENT_TIMER
    subscription_id: SubscriptionId
    fire_ordinal: FireOrdinal


ScheduleTarget = EventTimerTarget


class ScheduleRegistered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    purpose: SchedulePurpose
    due_at: OccurredAt
    target: ScheduleTarget

    @model_validator(mode="after")
    def _validate_purpose_target(self) -> Self:
        if self.target.purpose is not self.purpose:
            raise ValueError(
                "ScheduleRegistered purpose and target purpose must match; "
                f"purpose={self.purpose.value!r} "
                f"target_purpose={self.target.purpose.value!r}"
            )
        return self


class ScheduleFired(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    fired_at: OccurredAt


class ScheduleCancelled(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    reason: ScheduleCancelReason


__all__ = [
    "EventTimerTarget",
    "FireOrdinal",
    "ScheduleCancelReason",
    "ScheduleCancelled",
    "ScheduleFired",
    "ScheduleId",
    "SchedulePurpose",
    "ScheduleRegistered",
    "ScheduleTarget",
    "SubscriptionId",
]
