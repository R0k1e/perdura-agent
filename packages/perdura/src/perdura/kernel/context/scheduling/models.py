"""Frozen typed domain models for Job-owned durable schedules."""

from __future__ import annotations

from enum import StrEnum
from functools import cached_property
from typing import Annotated, Literal, Self

from perdura.abi.plugin.events import FireOrdinal, SubscriptionId
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.primitive.identities import (
    DeliveryId,
    MessageId,
    OccurredAt,
    RunId,
    ScheduleId,
    StepId,
    WorkItemId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class SchedulePurpose(StrEnum):
    EVENT_TIMER = "event_timer"
    DELIVERY_RETRY = "delivery_retry"
    WORK_DEADLINE = "work_deadline"
    SUSPEND_DEADLINE = "suspend_deadline"


class SchedulePhase(StrEnum):
    PENDING = "pending"
    FIRED = "fired"
    CANCELLED = "cancelled"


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


class DeliveryRetryTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    purpose: Literal[SchedulePurpose.DELIVERY_RETRY] = SchedulePurpose.DELIVERY_RETRY
    delivery_id: DeliveryId
    next_attempt: AttemptOrdinal

    @field_validator("delivery_id")
    @classmethod
    def _validate_delivery_id(cls, value: DeliveryId) -> DeliveryId:
        normalized = str(value).strip()
        if normalized == "":
            raise ValueError("DeliveryRetryTarget.delivery_id must be non-empty")
        return DeliveryId(normalized)


class WorkDeadlineTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    purpose: Literal[SchedulePurpose.WORK_DEADLINE] = SchedulePurpose.WORK_DEADLINE
    registration_id: MessageId
    work_item_id: WorkItemId


class SuspendDeadlineTarget(BaseModel):
    """The Step whose timed suspend this deadline ends."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    purpose: Literal[SchedulePurpose.SUSPEND_DEADLINE] = (
        SchedulePurpose.SUSPEND_DEADLINE
    )
    run_id: RunId
    step_id: StepId
    timeout_seconds: float = Field(gt=0)


ScheduleTarget = Annotated[
    EventTimerTarget | DeliveryRetryTarget | WorkDeadlineTarget | SuspendDeadlineTarget,
    Field(discriminator="purpose"),
]


class RegisterSchedule(BaseModel):
    """Validated input for creating one pending durable schedule."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    purpose: SchedulePurpose
    due_at: OccurredAt
    target: ScheduleTarget

    @model_validator(mode="after")
    def _validate_purpose_target(self) -> Self:
        if self.target.purpose is not self.purpose:
            raise ValueError(
                "RegisterSchedule purpose and target purpose must match; "
                f"purpose={self.purpose.value!r} "
                f"target_purpose={self.target.purpose.value!r}"
            )
        return self


class FireSchedule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    fired_at: OccurredAt


class CancelSchedule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    reason: ScheduleCancelReason
    message_id: MessageId | None = None
    occurred_at: OccurredAt | None = None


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


class ScheduleRecord(BaseModel):
    """Complete materialized state of one schedule."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    purpose: SchedulePurpose
    due_at: OccurredAt
    target: ScheduleTarget
    phase: SchedulePhase = SchedulePhase.PENDING
    fired_at: OccurredAt | None = None
    cancel_reason: ScheduleCancelReason | None = None

    @model_validator(mode="after")
    def _validate_terminal_evidence(self) -> Self:
        if self.target.purpose is not self.purpose:
            raise ValueError("ScheduleRecord purpose and target purpose must match")
        if self.phase is SchedulePhase.PENDING:
            if self.fired_at is not None or self.cancel_reason is not None:
                raise ValueError("pending ScheduleRecord cannot have terminal evidence")
            return self
        if self.phase is SchedulePhase.FIRED:
            if self.fired_at is None or self.cancel_reason is not None:
                raise ValueError("fired ScheduleRecord requires only fired_at")
            return self
        if self.fired_at is not None or self.cancel_reason is None:
            raise ValueError("cancelled ScheduleRecord requires only cancel_reason")
        return self


class ScheduleState(BaseModel):
    """Canonical immutable schedule slice reduced from the Job MessageLog."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schedules: tuple[ScheduleRecord, ...] = ()

    @field_validator("schedules")
    @classmethod
    def _validate_canonical_schedules(
        cls,
        value: tuple[ScheduleRecord, ...],
    ) -> tuple[ScheduleRecord, ...]:
        ids = tuple(record.schedule_id for record in value)
        if len(ids) != len(frozenset(ids)):
            raise ValueError("ScheduleState requires unique schedule ids")
        return tuple(sorted(value, key=lambda record: str(record.schedule_id)))

    # An index of `schedules`, built at most once per tuple. It keeps the tuple
    # it indexed so a copy whose `schedules` was replaced builds its own
    # rather than reading this one, which `model_copy` would carry over.
    @cached_property
    def _index(
        self,
    ) -> tuple[
        tuple[ScheduleRecord, ...],
        dict[ScheduleId, ScheduleRecord],
        tuple[ScheduleRecord, ...],
    ]:
        return (
            self.schedules,
            {record.schedule_id: record for record in self.schedules},
            tuple(
                record
                for record in self.schedules
                if record.phase is SchedulePhase.PENDING
            ),
        )

    def _current_index(
        self,
    ) -> tuple[
        tuple[ScheduleRecord, ...],
        dict[ScheduleId, ScheduleRecord],
        tuple[ScheduleRecord, ...],
    ]:
        index = self._index
        if index[0] is not self.schedules:
            del self.__dict__["_index"]
            index = self._index
        return index

    def get(self, schedule_id: ScheduleId) -> ScheduleRecord | None:
        return self._current_index()[1].get(schedule_id)

    def pending(self) -> tuple[ScheduleRecord, ...]:
        """Every schedule still waiting to fire, in canonical order."""

        return self._current_index()[2]

    def require(self, schedule_id: ScheduleId) -> ScheduleRecord:
        record = self.get(schedule_id)
        if record is None:
            raise KeyError(
                "ScheduleState.require: schedule does not exist; "
                f"schedule_id={schedule_id!r}"
            )
        return record


__all__ = [
    "CancelSchedule",
    "DeliveryRetryTarget",
    "EventTimerTarget",
    "FireOrdinal",
    "FireSchedule",
    "RegisterSchedule",
    "ScheduleCancelReason",
    "ScheduleCancelled",
    "ScheduleFired",
    "ScheduleId",
    "SchedulePhase",
    "SchedulePurpose",
    "ScheduleRecord",
    "ScheduleRegistered",
    "ScheduleState",
    "ScheduleTarget",
    "SubscriptionId",
    "SuspendDeadlineTarget",
    "WorkDeadlineTarget",
]
