"""Closed Job-owned event subscription and fire state."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Mapping
from itertools import pairwise
from typing import Literal

from perdura.abi.execution.done_when import ConditionRejection
from perdura.abi.plugin.events import (
    CodeActionSpec,
    EventActionKind,
    EventSourceValue,
    EventSubscription,
    EventSubscriptionStatus,
    FileEventValue,
    MsgActionSpec,
    RecurringTimerEventSource,
    SpawnHoldReason,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEventValue,
    TimerEverySource,
    WebhookEventValue,
    WorkItemEventSource,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    ScheduleId,
)
from perdura.primitive.identity_span import IdentitySpan
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class EventSubscriptionNotOwned(PermissionError):
    """An id that names no subscription of the Task that tried to cancel it.

    One refusal covers an id nothing registered and an id another Task owns,
    so a Task learns nothing about another Task's subscriptions from it.
    """

    def __init__(self, subscription_id: SubscriptionId) -> None:
        super().__init__(
            "Event subscription is not owned by the calling Task; "
            f"subscription_id={subscription_id!r}"
        )
        self.subscription_id = subscription_id

    @property
    def agent_sentence(self) -> str:
        return (
            f"No Event subscription of this Task has the id "
            f"{str(self.subscription_id)!r}, so nothing was cancelled. "
            "events.list_subscriptions() returns the subscriptions this Task "
            "can cancel."
        )


class RuntimeSubscriptionNotCancellable(PermissionError):
    """A cancel, by its owner Task, of a subscription the runtime set up."""

    def __init__(self, subscription_id: SubscriptionId) -> None:
        super().__init__(
            "Event subscription was registered by the runtime and is not "
            f"cancellable by its Task; subscription_id={subscription_id!r}"
        )
        self.subscription_id = subscription_id

    @property
    def agent_sentence(self) -> str:
        return (
            f"The Event subscription {str(self.subscription_id)!r} is the "
            "runtime's: it set this watch up for this Task and only it ends "
            "it, so nothing was cancelled. A listed row whose origin is "
            "'agent' is this Task's own to cancel."
        )


class EventSubscriptionRegistered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    subscription: EventSubscription
    code_goal_revision: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    timer_armed: bool = False
    timer_due_at: OccurredAt | None = None


class EventSubscriptionUpdated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    subscription: EventSubscription


class EventSubscriptionCancelled(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    subscription_id: SubscriptionId


class EventSubscriptionResumed(BaseModel):
    """A paused subscription fires again, its failure streak cleared."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    subscription_id: SubscriptionId


class SpawnFireReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventActionKind.SPAWN] = EventActionKind.SPAWN
    registration_id: MessageId
    selected: bool


class EventFired(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    source: EventSourceValue
    action: MsgActionSpec | CodeActionSpec | SpawnFireReference = Field(
        discriminator="kind"
    )
    timer_due_at: OccurredAt | None = None
    # The timer occurrence that used the subscription's last firing: nothing
    # fires after it, so its notice tells the owner the subscription ended.
    last_firing: bool = Field(default=False, exclude_if=lambda value: not value)


class EventTimerMissed(BaseModel):
    """Fact: timer occurrences whose time passed while the Host was stopped or
    the machine slept, recorded instead of being run late.

    ``missed_count`` occurrences fell from ``first_missed_at`` through
    ``last_missed_at``; none of them fired or used a count. ``next_due_at`` is
    the subscription's next regular time, or None when nothing fires after the
    missed ones, which ends the subscription.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    owner_context_id: ContextId
    schedule_id: ScheduleId
    missed_count: int = Field(ge=1)
    first_missed_at: OccurredAt
    last_missed_at: OccurredAt
    next_due_at: OccurredAt | None

    @model_validator(mode="after")
    def _ordered_period(self) -> EventTimerMissed:
        if self.last_missed_at < self.first_missed_at:
            raise ValueError("A missed period cannot end before it starts")
        if self.next_due_at is not None and self.next_due_at <= self.last_missed_at:
            raise ValueError("A timer resumes after the firings it missed")
        return self


class EventSourceConditionFailed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    source: EventSourceValue
    reason: ConditionRejection
    detail: str = Field(min_length=1, max_length=512)


class EventSubscriptionRecord(BaseModel):
    """A retained rule, its occurrence count, and the Spawn dispatch slots."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription: EventSubscription
    registered_message_id: MessageId
    code_goal_revision: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    cancelled: bool = False
    fire_count: int = Field(default=0, ge=0)
    # Timer occurrences that passed while the Host was stopped or the machine
    # slept. They never fired and used no count.
    missed_count: int = Field(default=0, ge=0)
    last_fired_message_id: MessageId | None = None
    pending_spawn_fire_id: MessageId | None = None
    pending_spawn_fired_at: OccurredAt | None = None
    active_spawn_operation_id: OperationId | None = None
    active_spawn_fired_at: OccurredAt | None = None
    spawn_failure_streak: int = Field(default=0, ge=0, le=3)
    spawn_hold: SpawnHoldReason | None = None

    @property
    def status(self) -> EventSubscriptionStatus:
        """The subscription's full public status, derived here and nowhere else."""

        for holds_for, status in _SUBSCRIPTION_STATUS_RULES:
            if holds_for(self):
                return status
        raise ValueError(
            "EventSubscriptionRecord.status: no rule claimed this subscription; "
            f"subscription_id={self.subscription.subscription_id!r} "
            f"cancelled={self.cancelled!r} fire_count={self.fire_count} "
            f"source={self.subscription.source.kind.value!r}"
        )


def _is_cancelled(record: EventSubscriptionRecord) -> bool:
    return record.cancelled


def _is_exhausted(record: EventSubscriptionRecord) -> bool:
    source = record.subscription.source
    if timer_fires_once(source) and record.missed_count > 0:
        # A one-off timer whose only time passed unfired has nothing left.
        return True
    if isinstance(source, (TimerAtSource, WorkItemEventSource)):
        return record.fire_count > 0
    if isinstance(source, RecurringTimerEventSource):
        # A one-shot relative timer (formerly `TimerAfterSource`) is
        # `TimerEverySource(max_fires=1)`: this branch already exhausts it
        # after its one fire, identically to the absolute-timer branch above.
        return record.fire_count >= source.max_fires
    return False


def timer_fires_once(source: object) -> bool:
    """A timer with one firing: timer.at, timer.after, or a max_fires of one.

    A missed one-off has no next regular time, so missing it ends it.
    """

    if isinstance(source, TimerAtSource):
        return True
    return isinstance(source, TimerEverySource | TimerCronSource) and (
        source.max_fires == 1
    )


def _is_paused(record: EventSubscriptionRecord) -> bool:
    return record.spawn_hold is not None


def _is_active(record: EventSubscriptionRecord) -> bool:
    return not (_is_cancelled(record) or _is_paused(record) or _is_exhausted(record))


_SUBSCRIPTION_STATUS_RULES: tuple[
    tuple[Callable[[EventSubscriptionRecord], bool], EventSubscriptionStatus], ...
] = (
    (_is_cancelled, EventSubscriptionStatus.CANCELLED),
    (_is_paused, EventSubscriptionStatus.PAUSED),
    (_is_exhausted, EventSubscriptionStatus.EXHAUSTED),
    (_is_active, EventSubscriptionStatus.ACTIVE),
)

# These rules are the whole derivation, so they must name every status exactly
# once. A status no rule names is one nothing can ever report; a status two
# rules name has no single origin, which is the split this vocabulary replaced.
_RULED_STATUSES = tuple(status for _, status in _SUBSCRIPTION_STATUS_RULES)
if len(_RULED_STATUSES) != len(EventSubscriptionStatus) or frozenset(
    _RULED_STATUSES
) != frozenset(EventSubscriptionStatus):
    raise ValueError(
        "perdura.kernel.context.events.models: the subscription status derivation must "
        "name every EventSubscriptionStatus exactly once; "
        f"ruled={[status.value for status in _RULED_STATUSES]!r} "
        f"declared={[status.value for status in EventSubscriptionStatus]!r}"
    )


class EventState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    subscriptions: tuple[EventSubscriptionRecord, ...] = ()

    @field_validator("subscriptions")
    @classmethod
    def _canonical_records(
        cls, value: tuple[EventSubscriptionRecord, ...]
    ) -> tuple[EventSubscriptionRecord, ...]:
        ids = tuple(record.subscription.subscription_id for record in value)
        if len(ids) != len(frozenset(ids)):
            raise ValueError("EventState requires unique subscription ids")
        return tuple(
            sorted(value, key=lambda record: str(record.subscription.subscription_id))
        )

    def get(self, subscription_id: SubscriptionId) -> EventSubscriptionRecord | None:
        position = bisect_left(
            self.subscriptions,
            subscription_id,
            key=lambda record: record.subscription.subscription_id,
        )
        if position < len(self.subscriptions):
            record = self.subscriptions[position]
            if record.subscription.subscription_id == subscription_id:
                return record
        return None

    def require(self, subscription_id: SubscriptionId) -> EventSubscriptionRecord:
        record = self.get(subscription_id)
        if record is None:
            raise KeyError(
                f"Event subscription does not exist; subscription_id={subscription_id!r}"
            )
        return record

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> EventState | None:
        """Admit a change whose records stay in subscription-id order, unique.

        Outside the span the records are the ones already admitted, in order,
        so the order and uniqueness hold when they hold across the span and
        its two neighbours. Anything else is left to the whole validator,
        which sorts or refuses it.
        """

        del candidate
        if not isinstance(previous, cls):
            return None
        admitted = cls.model_construct(set(fields), **fields)
        span = spans.get("subscriptions")
        if span is None:
            return admitted
        records = admitted.subscriptions
        keys = tuple(
            str(record.subscription.subscription_id)
            for record in records[
                max(span.start - 1, 0) : min(span.resulting_stop + 1, len(records))
            ]
        )
        if any(left >= right for left, right in pairwise(keys)):
            return None
        return admitted

    def _position(self, subscription_id: SubscriptionId) -> int:
        return bisect_left(
            self.subscriptions,
            subscription_id,
            key=lambda record: record.subscription.subscription_id,
        )

    def replace(self, replacement: EventSubscriptionRecord) -> EventState:
        """This state with one record replaced where it stands.

        Nothing is validated here: the state a command installs is validated
        once, through `admit_change`, by the domain-command boundary.
        """

        subscription_id = replacement.subscription.subscription_id
        self.require(subscription_id)
        position = self._position(subscription_id)
        records = self.subscriptions
        return EventState.model_construct(
            subscriptions=(
                *records[:position],
                replacement,
                *records[position + 1 :],
            )
        )

    def register(
        self,
        subscription: EventSubscription,
        message_id: MessageId,
        *,
        code_goal_revision: int | None = None,
    ) -> EventState:
        if self.get(subscription.subscription_id) is not None:
            raise ValueError(
                "EventState.register: duplicate subscription; "
                f"subscription_id={subscription.subscription_id!r}"
            )
        position = self._position(subscription.subscription_id)
        records = self.subscriptions
        return EventState.model_construct(
            subscriptions=(
                *records[:position],
                EventSubscriptionRecord(
                    subscription=subscription,
                    registered_message_id=message_id,
                    code_goal_revision=code_goal_revision,
                ),
                *records[position:],
            )
        )

    def update(self, subscription: EventSubscription) -> EventState:
        record = self.require(subscription.subscription_id)
        if record.cancelled:
            raise ValueError(
                "EventState.update: subscription was cancelled; "
                f"subscription_id={subscription.subscription_id!r}"
            )
        return self.replace(record.model_copy(update={"subscription": subscription}))

    def resume(self, subscription_id: SubscriptionId) -> EventState:
        """Clear a paused subscription's hold and its failure streak."""

        record = self.require(subscription_id)
        if record.status is not EventSubscriptionStatus.PAUSED:
            raise ValueError(
                "EventState.resume: subscription is not paused; "
                f"subscription_id={subscription_id!r} status={record.status.value!r}"
            )
        return self.replace(
            record.model_copy(update={"spawn_hold": None, "spawn_failure_streak": 0})
        )

    def cancel(self, subscription_ids: frozenset[SubscriptionId]) -> EventState:
        """Record that these subscriptions will never fire again."""

        already_cancelled = tuple(
            subscription_id
            for subscription_id in sorted(subscription_ids)
            if self.require(subscription_id).cancelled
        )
        if already_cancelled:
            raise ValueError(
                "EventState.cancel: subscription was already cancelled; "
                f"subscription_ids={already_cancelled!r}"
            )
        return EventState(
            subscriptions=tuple(
                record.model_copy(
                    update={
                        "cancelled": True,
                        "pending_spawn_fire_id": None,
                        "pending_spawn_fired_at": None,
                    }
                )
                if record.subscription.subscription_id in subscription_ids
                else record
                for record in self.subscriptions
            )
        )


__all__ = [
    "EventFired",
    "EventSourceConditionFailed",
    "EventSourceValue",
    "EventState",
    "EventSubscription",
    "EventSubscriptionCancelled",
    "EventSubscriptionNotOwned",
    "EventSubscriptionRecord",
    "EventSubscriptionRegistered",
    "EventSubscriptionResumed",
    "EventSubscriptionUpdated",
    "EventTimerMissed",
    "FileEventValue",
    "RuntimeSubscriptionNotCancellable",
    "TimerEventValue",
    "WebhookEventValue",
    "timer_fires_once",
]
