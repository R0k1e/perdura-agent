"""Closed Job-owned event subscription and fire state."""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256

from perdura.abi.execution.done_when import ConditionRejection
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSourceValue,
    EventSubscription,
    EventSubscriptionStatus,
    FireOrdinal,
    RecurringTimerEventSource,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    WebhookEventValue,
    WorkItemEventSource,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    ScheduleId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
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
    # The time a timer waits for now; facts of v0.1.4 have it in an entry of its own.
    next_due_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class EventSubscriptionCancelled(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    subscription_id: SubscriptionId


class EventSubscriptionResumed(BaseModel):
    """A paused subscription fires again, its failure streak cleared."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    subscription_id: SubscriptionId
    # The time a timer waits for now; facts of v0.1.4 have it in an entry of its own.
    next_due_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class EventFired(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    source: EventSourceValue
    # The subscription's function, or None for a firing that wakes the model.
    action: EventFunctionAction | None = None
    timer_due_at: OccurredAt | None = None
    # The timer occurrence that used the subscription's last firing: nothing
    # fires after it, so its notice tells the owner the subscription ended.
    last_firing: bool = Field(default=False, exclude_if=lambda value: not value)
    # The message input a message-source subscription claimed with this firing.
    claimed_input: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Set only on a firing of a released `spawn` action: whether its command
    # was to run, or was skipped because an earlier firing's still waited.
    # The Operation that ran it is claimed by the firing's own Message.
    command_selected: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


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
    """A retained rule, its occurrence count, and why it is held, if it is."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription: EventSubscription
    registered_message_id: MessageId
    registered_at: OccurredAt
    last_fired_at: OccurredAt | None = None
    # The next time of a timer. It stays through a pause, since a resumed
    # interval counts on from it; whether the timer waits, `waits_until` says.
    due_at: OccurredAt | None = None
    code_goal_revision: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    cancelled: bool = False
    fire_count: int = Field(default=0, ge=0)
    # Timer occurrences that passed while the Host was stopped or the machine
    # slept. They never fired and used no count.
    missed_count: int = Field(default=0, ge=0)
    hold: SubscriptionHoldReason | None = None
    # The first CodeRun number after the last resume. An earlier firing that
    # still runs then belongs to the series the pause ended.
    counts_from: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)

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

    @property
    def waits_until(self) -> OccurredAt | None:
        """The time this timer fires at, None while it cannot fire."""

        return self.due_at if self.status is EventSubscriptionStatus.ACTIVE else None

    @property
    def schedule_id(self) -> ScheduleId:
        """The occurrence that comes next, by its subscription and ordinal."""

        return derive_event_schedule_id(
            self.subscription.subscription_id, FireOrdinal(self.fire_count + 1)
        )


def derive_event_schedule_id(
    subscription_id: SubscriptionId, fire_ordinal: FireOrdinal
) -> ScheduleId:
    digest = sha256(
        f"event-schedule\x00{subscription_id}\x00{fire_ordinal}".encode()
    ).hexdigest()
    return ScheduleId(digest[:32])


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
        return source.max_fires is not None and record.fire_count >= source.max_fires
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
    return record.hold is not None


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


__all__ = [
    "EventFired",
    "EventSourceConditionFailed",
    "EventSubscription",
    "EventSubscriptionCancelled",
    "EventSubscriptionNotOwned",
    "EventSubscriptionRecord",
    "EventSubscriptionRegistered",
    "EventSubscriptionResumed",
    "EventSubscriptionUpdated",
    "EventTimerMissed",
    "RuntimeSubscriptionNotCancellable",
    "WebhookEventValue",
    "timer_fires_once",
]
