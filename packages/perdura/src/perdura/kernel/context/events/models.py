"""Closed Job-owned event subscription and fire state."""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
from typing import NewType

from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, RequestFlags
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FilesystemWatchSource,
    FireOrdinal,
    RecurringTimerEventSource,
    RuntimeEventSourceSpec,
    SubscriptionHoldReason,
    SubscriptionId,
    SubscriptionName,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    WebhookEventValue,
    WorkItemEventSource,
)
from perdura.kernel.inbox.request_source import (
    InputFact,
    RequestSource,
    RequestSourceKind,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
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


EventActionId = NewType("EventActionId", str)


def event_action_id(action: EventFunctionAction) -> EventActionId:
    """The name of a function by its content: another text is another function."""

    digest = sha256(f"{action.name}\x00{action.code}".encode()).hexdigest()
    return EventActionId(digest[:32])


class HeldSubscription(BaseModel):
    """An `EventSubscription` whose function is named; its own row holds the code."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    owner_context_id: ContextId
    registered_by_run_id: RunId | None = None
    source: RuntimeEventSourceSpec
    filesystem_source: FilesystemWatchSource | None
    action: EventActionId | None = None
    notify: CodeRunNotify = CodeRunNotify.ON_FAILURE
    origin: EventSubscriptionOrigin
    name: SubscriptionName = None
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    allowed_once: tuple[AlwaysAllowEntry, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    @classmethod
    def of(cls, subscription: EventSubscription) -> HeldSubscription:
        action = subscription.action
        return cls.model_validate(
            {
                **dict(subscription),
                "action": None if action is None else event_action_id(action),
            }
        )


class EventSubscriptionRegistered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    subscription: HeldSubscription
    code_goal_revision: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    timer_armed: bool = False
    timer_due_at: OccurredAt | None = None


class EventSubscriptionUpdated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    subscription: HeldSubscription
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


class EventFired(InputFact):
    """A subscription fired. What occurred is in the row of the occurrence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    # It runs the subscription's function; any other firing wakes the model.
    runs_code: bool = Field(default=False, exclude_if=lambda value: not value)
    timer_due_at: OccurredAt | None = None
    # The timer occurrence that used the subscription's last firing: nothing
    # fires after it, so its notice tells the owner the subscription ended.
    last_firing: bool = Field(default=False, exclude_if=lambda value: not value)
    # The message input a message-source subscription claimed with this firing.
    claimed_input: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(
            kind=RequestSourceKind.SUBSCRIPTION, key=str(self.subscription_id)
        )


class EventTimerMissed(InputFact):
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

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(
            kind=RequestSourceKind.SUBSCRIPTION, key=str(self.subscription_id)
        )


class EventSourceConditionFailed(BaseModel):
    """An arrival did not fire. The row of the occurrence says which and why."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId


class CommandTotals(BaseModel):
    """The completed work of a subscription, ordered by firing time."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    attempts: int = 0
    skipped: int = 0
    duration_ms: float | None = None
    fired_at: OccurredAt | None = None
    status: OperationOutcome | None = None
    exit_code: int | None = None

    def ended(
        self,
        at: OccurredAt,
        status: OperationOutcome | None,
        duration_ms: float | None,
        exit_code: int | None = None,
    ) -> CommandTotals:
        duration = self.duration_ms
        if duration_ms is not None:
            duration = (duration or 0) + duration_ms
        latest = (
            {"fired_at": at, "status": status, "exit_code": exit_code}
            if self.fired_at is None or at >= self.fired_at
            else {}
        )
        return self.model_copy(
            update={"attempts": self.attempts + 1, "duration_ms": duration, **latest}
        )

    def skipped_one(self) -> CommandTotals:
        return self.model_copy(update={"skipped": self.skipped + 1})


class EventSubscriptionRecord(BaseModel):
    """A retained rule, its occurrence count, and why it is held, if it is."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription: HeldSubscription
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
    commands: CommandTotals = Field(
        default_factory=CommandTotals, exclude_if=lambda value: value == CommandTotals()
    )
    # Timer occurrences that passed while the Host was stopped or the machine
    # slept. They never fired and used no count.
    missed_count: int = Field(default=0, ge=0)
    hold: SubscriptionHoldReason | None = None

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
    def used_up(self) -> bool:
        """Whether it fired its last time; a pause leaves that so, a cancel does not."""

        return not self.cancelled and _is_exhausted(self)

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
    "CommandTotals",
    "EventActionId",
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
    "HeldSubscription",
    "RuntimeSubscriptionNotCancellable",
    "WebhookEventValue",
    "event_action_id",
    "timer_fires_once",
]
