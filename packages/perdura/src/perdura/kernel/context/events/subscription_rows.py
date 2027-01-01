"""Register, change, end and resume a subscription, and tell of its source.

A timer subscription holds the one time it waits for, so the Host never finds a
time whose subscription no longer wants it. A time that passed while the Host
was down is never fired late: it is reported once, and the timer waits for its
next regular time.
"""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    REGISTER_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    UPDATE_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventSubscription,
    EventSubscriptionStatus,
    MessageEventSource,
    RegisterEventSubscription,
    ResumeEventSubscription,
    SubscriptionHoldReason,
    TimerCronSource,
    TimerEventSource,
    UpdateEventSubscription,
    WorkItemEventSource,
)
from perdura.kernel.context.events.commands import (
    RECORD_MISSED_EVENT_TIMER,
    RecordMissedEventTimer,
    _missed_occurrences,
    first_event_timer_due,
    resumed_timer_due,
)
from perdura.kernel.context.events.firing_rows import (
    drop_unowned_firings,
    due_timer,
    event_source,
    hand_over_firings,
    subscription_row,
)
from perdura.kernel.context.events.messages import (
    EVENT_SUBSCRIPTION_CANCELLED,
    EVENT_SUBSCRIPTION_REGISTERED,
    EVENT_SUBSCRIPTION_RESUMED,
    EVENT_SUBSCRIPTION_UPDATED,
    EVENT_TIMER_MISSED,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionCancelled,
    EventSubscriptionRecord,
    EventSubscriptionRegistered,
    EventSubscriptionResumed,
    EventSubscriptionUpdated,
    EventTimerMissed,
    HeldSubscription,
)
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceKind,
    UnavailableSource,
    source_failure_fact,
)
from perdura.kernel.context.events.subscription_reads import readable_subscription
from perdura.kernel.context.rows import (
    SUBSCRIPTION,
    UNAVAILABLE_SOURCE,
    ContextTransaction,
)
from perdura.kernel.inbox.claims import receive_own_fact
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel


def _state(
    tx: ContextTransaction,
    message_id: MessageId,
    name: MessageName,
    fact: BaseModel,
    at: OccurredAt,
    *,
    caused_by: MessageId | None = None,
) -> None:
    tx.fact(message_id, name, fact, at=at, source=event_source(), caused_by=caused_by)


def _id(domain: str, *parts: str) -> str:
    return sha256("\x00".join((domain, *parts)).encode()).hexdigest()[:32]


def _held(tx: ContextTransaction, subscription: EventSubscription) -> HeldSubscription:
    """The subscription as its row holds it, and its function in a row of its own."""

    if subscription.action is not None:
        tx.put(subscription.action)
    return HeldSubscription.of(subscription)


def register_subscription(
    tx: ContextTransaction, data: RegisterEventSubscription
) -> None:
    """Register a subscription; one whose owner has ended is closed at once.

    A closed Context has nobody to deliver a firing to. A registration that
    was under way when it closed is recorded and cancelled together, and its
    timer waits for no time.
    """

    context, subscription = tx.context, data.subscription
    subscription_id, source = subscription.subscription_id, subscription.source
    if subscription.owner_context_id != context.context_id:
        raise ValueError("Event subscription belongs to another Context")
    if tx.number(SUBSCRIPTION, str(subscription_id)) is not None:
        raise ValueError(
            "event registration requires a unique subscription id; "
            f"subscription_id={subscription_id!r}"
        )
    ended = context.lifecycle is ContextLifecycle.CLOSED
    due = (
        first_event_timer_due(source, data.occurred_at)
        if not ended and isinstance(source, TimerEventSource)
        else None
    )
    held = _held(tx, subscription)
    tx.put(
        EventSubscriptionRecord(
            subscription=held,
            registered_message_id=data.event_message_id,
            registered_at=data.occurred_at,
            due_at=due,
            code_goal_revision=data.code_goal_revision,
            cancelled=ended,
        )
    )
    _state(
        tx,
        data.event_message_id,
        EVENT_SUBSCRIPTION_REGISTERED,
        EventSubscriptionRegistered(
            subscription=held,
            code_goal_revision=data.code_goal_revision,
            timer_armed=due is not None,
            timer_due_at=due if isinstance(source, TimerCronSource) else None,
        ),
        data.occurred_at,
    )
    if ended:
        _state(
            tx,
            MessageId(_id("event-owner-ended-cancellation", data.event_message_id)),
            EVENT_SUBSCRIPTION_CANCELLED,
            EventSubscriptionCancelled(subscription_id=subscription_id),
            data.occurred_at,
            caused_by=data.event_message_id,
        )


def update_subscription(tx: ContextTransaction, data: UpdateEventSubscription) -> None:
    """Replace what a subscription watches and does; its firings still count."""

    subscription = data.subscription
    subscription_id, source = subscription.subscription_id, subscription.source
    record = subscription_row(tx, subscription_id)
    sources = (record.subscription.source, source)
    if any(isinstance(item, WorkItemEventSource) for item in sources):
        raise ValueError("WorkItem subscriptions use their original registration")
    if any(isinstance(item, MessageEventSource) for item in sources):
        raise ValueError("Message subscriptions use their original registration")
    if record.cancelled:
        raise ValueError(
            "event_commands.decide_update_event_subscription: subscription "
            f"was cancelled; subscription_id={subscription_id!r}"
        )
    due = (
        first_event_timer_due(source, data.occurred_at)
        if isinstance(source, TimerEventSource)
        else None
    )
    held = _held(tx, subscription)
    changed = record.model_copy(update={"subscription": held, "due_at": due})
    if (
        record.hold is SubscriptionHoldReason.RECORD_UNREADABLE
        and held.action is not None
    ):
        # Another function repairs it: what waited for the damaged one runs.
        changed = changed.model_copy(update={"hold": None})
        hand_over_firings(tx, subscription_id, held.action)
    tx.put(changed)
    _state(
        tx,
        data.event_message_id,
        EVENT_SUBSCRIPTION_UPDATED,
        EventSubscriptionUpdated(subscription=held, next_due_at=changed.waits_until),
        data.occurred_at,
    )
    drop_unowned_firings(tx)


def cancel_subscription(tx: ContextTransaction, data: CancelEventSubscription) -> None:
    """End a subscription and its firings not yet run.

    Nothing of a damaged row can be kept, so it goes. What the subscription was,
    the fact of its registration still says.
    """

    if isinstance(readable_subscription(tx, data.subscription_id), StoredRowInvalid):
        tx.discard(SUBSCRIPTION, str(data.subscription_id))
    else:
        record = subscription_row(tx, data.subscription_id)
        if record.cancelled:
            raise ValueError(
                "event_commands.decide_cancel_event_subscription: subscription "
                f"was already cancelled; subscription_id={data.subscription_id!r}"
            )
        tx.put(record.model_copy(update={"cancelled": True}))
    tx.delete(
        tx.get(
            UNAVAILABLE_SOURCE, SourceKind.FILE_EVENTS.value, str(data.subscription_id)
        )
    )
    _state(
        tx,
        data.event_message_id,
        EVENT_SUBSCRIPTION_CANCELLED,
        EventSubscriptionCancelled(subscription_id=data.subscription_id),
        data.occurred_at,
    )
    drop_unowned_firings(tx)


def resume_subscription(tx: ContextTransaction, data: ResumeEventSubscription) -> None:
    """Let a paused subscription fire again, a timer from its next regular time."""

    record = subscription_row(tx, data.subscription_id)
    if record.status is not EventSubscriptionStatus.PAUSED:
        raise ValueError(
            "event_commands.decide_resume_event_subscription: subscription is "
            f"not paused; subscription_id={data.subscription_id!r} "
            f"status={record.status.value!r}"
        )
    due = resumed_timer_due(record, data.occurred_at)
    resumed = record.model_copy(update={"hold": None, "due_at": due})
    tx.put(resumed)
    _state(
        tx,
        data.event_message_id,
        EVENT_SUBSCRIPTION_RESUMED,
        EventSubscriptionResumed(
            subscription_id=data.subscription_id, next_due_at=resumed.waits_until
        ),
        data.occurred_at,
    )


def record_missed_timer(tx: ContextTransaction, data: RecordMissedEventTimer) -> None:
    """Report the times that passed with nobody to fire them, once.

    None of them fires or uses a count. The owner is told whatever the
    subscription does, since no code ran to report anything.
    """

    record, source, due = due_timer(
        tx, data.schedule_id, data.observed_at, needs="missed timer firings require"
    )
    count, last, next_due = _missed_occurrences(
        source, due, data.observed_at, record.fire_count
    )
    owner = record.subscription.owner_context_id
    tx.put(
        record.model_copy(
            update={"missed_count": record.missed_count + count, "due_at": next_due}
        )
    )
    missed = EventTimerMissed(
        subscription_id=record.subscription.subscription_id,
        owner_context_id=owner,
        schedule_id=data.schedule_id,
        missed_count=count,
        first_missed_at=due,
        last_missed_at=last,
        next_due_at=next_due,
    )
    _state(
        tx,
        data.missed_message_id,
        EVENT_TIMER_MISSED,
        missed,
        data.observed_at,
    )
    if owner == tx.context.context_id:
        receive_own_fact(tx, missed)


def record_source_failure(tx: ContextTransaction, data: RecordSourceFailure) -> None:
    """Tell the Context that a source refused an item, failed, or works again."""

    message_name, fact = source_failure_fact(data)
    tx.fact(
        data.message_id,
        message_name,
        fact,
        at=data.occurred_at,
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            component_id=RuntimeComponentId("actor:job:event-source"),
            content_authority=MessageAuthority.RUNTIME,
        ),
    )
    kind, name = data.source.kind, data.source.name
    if kind is SourceKind.FILE_EVENTS:
        if data.handling is SourceHandling.UNAVAILABLE:
            tx.put(UnavailableSource(kind=kind, name=name))
        elif data.handling is SourceHandling.RESTORED:
            tx.delete(tx.get(UNAVAILABLE_SOURCE, kind.value, name))
    if data.owner_context_id == tx.context.context_id:
        receive_own_fact(tx, fact)


SUBSCRIPTION_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    REGISTER_EVENT_SUBSCRIPTION: row_command(
        RegisterEventSubscription, register_subscription
    ),
    UPDATE_EVENT_SUBSCRIPTION: row_command(
        UpdateEventSubscription, update_subscription
    ),
    CANCEL_EVENT_SUBSCRIPTION: row_command(
        CancelEventSubscription, cancel_subscription
    ),
    RESUME_EVENT_SUBSCRIPTION: row_command(
        ResumeEventSubscription, resume_subscription
    ),
    RECORD_MISSED_EVENT_TIMER: row_command(RecordMissedEventTimer, record_missed_timer),
    RECORD_SOURCE_FAILURE: row_command(RecordSourceFailure, record_source_failure),
}


__all__ = ["SUBSCRIPTION_COMMANDS"]
