"""Fire a subscription: count the firing, and hand it to the one who acts on it.

A firing is one fact. In the same transaction it is counted on its
subscription and goes to one consumer: the subscription's function, for which
it waits as a pending firing until that code is submitted, or the model of the
owning Context, as an input. A message a subscription takes is claimed there
too, so nobody else answers it.
"""

from __future__ import annotations

from fnmatch import fnmatch

from perdura.abi.execution.done_when import evaluate_condition
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSource,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    RECORD_EXTERNAL_EVENT_FIRE,
    EventSourceKind,
    EventSubscriptionStatus,
    FileEventSource,
    FileEventValue,
    FireEventTimer,
    FireOrdinal,
    MessageEventSource,
    MessageEventValue,
    RecordExternalEventFire,
    RecurringTimerEventSource,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerCronSource,
    TimerEventSource,
    TimerEventValue,
    WebhookEventSource,
    WebhookEventValue,
    WorkItemEventSource,
    WorkItemEventValue,
)
from perdura.kernel.communication.transform import MESSAGE_PREVIEW_CHARS
from perdura.kernel.context.code_run_state import (
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.commands import (
    derive_event_schedule_id,
    next_recurring_due,
    within_max_fires,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventSourceConditionFailed,
    EventSubscriptionRecord,
)
from perdura.kernel.context.events.pending_firings import (
    EventFiringDispatchRefused,
    PendingEventFiring,
)
from perdura.kernel.context.routing import (
    CLAIM_MESSAGE_FOR_SUBSCRIPTION,
    ClaimMessageForSubscription,
)
from perdura.kernel.context.rows import (
    CODE_RUN_SETTLEMENT,
    INPUT,
    PENDING_FIRING,
    SCHEDULE,
    SUBSCRIPTION,
    ContextTransaction,
    context_of,
)
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    ScheduleCancelReason,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
)
from perdura.kernel.inbox.claims import (
    end_inputs,
    goal_revision,
    receive_own_fact,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    ScheduleId,
)
from perdura.primitive.text import clip_cell
from returns.result import Failure

# Firings read at a time to find the latest that counted.
_JUDGED_PAGE = 8


def event_source(
    authority: MessageAuthority = MessageAuthority.RUNTIME,
) -> RuntimeMessageSource:
    """Who states an event fact; a webhook's content is not the Runtime's."""

    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        component_id=RuntimeComponentId("actor:job:event"),
        content_authority=authority,
    )


def subscription_row(
    rows: RowReader, subscription_id: SubscriptionId
) -> EventSubscriptionRecord:
    record = rows.get(SUBSCRIPTION, str(subscription_id))
    if record is None:
        raise KeyError(
            f"Event subscription does not exist; subscription_id={subscription_id!r}"
        )
    return record


def pending_timers(
    rows: RowReader, subscription_id: SubscriptionId
) -> tuple[ScheduleRecord, ...]:
    """The times a subscription still waits for: one, or none."""

    pending = tuple(
        schedule
        for schedule in rows.where(SCHEDULE, "live", "1")
        if isinstance(schedule.target, EventTimerTarget)
        and schedule.target.subscription_id == subscription_id
    )
    if len(pending) > 1:
        raise ValueError("event subscription has multiple pending timer schedules")
    return pending


def arm_timer(
    tx: ContextTransaction,
    schedule_id: ScheduleId,
    due_at: OccurredAt,
    target: EventTimerTarget,
) -> ScheduleRecord:
    """Wait for one time of a subscription's timer.

    The ended times before it go. While none is armed the last one stays,
    since a resumed interval counts on from it.
    """

    if tx.get(SCHEDULE, str(schedule_id)) is not None:
        raise ValueError(
            f"event timer schedule already exists; schedule_id={schedule_id!r}"
        )
    ended = [
        held
        for held in tx.where(SCHEDULE, "subscription", str(target.subscription_id))
        if held.phase is not SchedulePhase.PENDING
    ]
    tx.delete(*ended)
    schedule = ScheduleRecord(
        schedule_id=schedule_id,
        purpose=SchedulePurpose.EVENT_TIMER,
        due_at=due_at,
        target=target,
    )
    tx.put(schedule)
    return schedule


def disarm(
    tx: ContextTransaction, schedule: ScheduleRecord, reason: ScheduleCancelReason
) -> None:
    tx.put(
        schedule.model_copy(
            update={"phase": SchedulePhase.CANCELLED, "cancel_reason": reason}
        )
    )


def due_timer(
    rows: RowReader, schedule_id: ScheduleId, at: OccurredAt, *, needs: str
) -> tuple[ScheduleRecord, EventTimerTarget, EventSubscriptionRecord]:
    """A pending time that has come, and the subscription it is for."""

    schedule = rows.get(SCHEDULE, str(schedule_id))
    # A time that ended is gone as soon as the next one is armed.
    if schedule is None or schedule.phase is not SchedulePhase.PENDING:
        raise ValueError(f"{needs} a pending schedule")
    if not isinstance(target := schedule.target, EventTimerTarget):
        raise ValueError(f"{needs} an event timer target")
    if at < schedule.due_at:
        raise ValueError("event timer schedule is not due")
    return schedule, target, subscription_row(rows, target.subscription_id)


def _fire(
    tx: ContextTransaction,
    record: EventSubscriptionRecord,
    fired: EventFired,
    message_id: MessageId,
    *,
    at: OccurredAt,
    source: MessageSource,
    caused_by: MessageId | None = None,
) -> None:
    """Count one firing and give it to the function, or else to the model."""

    if record.status is not EventSubscriptionStatus.ACTIVE:
        raise ValueError(
            "event fire requires a subscription that was not cancelled; "
            f"subscription_id={fired.subscription_id!r}"
        )
    counted = record.model_copy(
        update={
            "fire_count": record.fire_count + 1,
            "last_fired_message_id": message_id,
        }
    )
    tx.put(counted)
    position = tx.fact(
        message_id, EVENT_FIRED, fired, at=at, source=source, caused_by=caused_by
    )
    owner = tx.context.context_id
    firing = PendingEventFiring.from_fire(
        fired,
        message_id=message_id,
        position=position,
        record=counted,
        owner=owner,
        goal_revision=goal_revision(tx),
    )
    if firing is not None:
        tx.put(firing)
    elif fired.action is None and record.subscription.owner_context_id == owner:
        receive_own_fact(tx)


def fire_timer(tx: ContextTransaction, data: FireEventTimer) -> None:
    """Fire a timer at its time, and wait for its next regular one."""

    schedule, target, record = due_timer(
        tx, data.schedule_id, data.fired_at, needs="event timer fire requires"
    )
    if record.status is not EventSubscriptionStatus.ACTIVE:
        raise ValueError(
            "event_commands.decide_fire_event_timer: subscription was cancelled; "
            f"subscription_id={target.subscription_id!r} "
            f"schedule_id={data.schedule_id!r}"
        )
    source = record.subscription.source
    if not isinstance(source, TimerEventSource):
        raise ValueError("event timer target points to a non-timer subscription")
    if target.fire_ordinal != record.fire_count + 1:
        raise ValueError("event timer fire must use the next occurrence ordinal")
    following = FireOrdinal(record.fire_count + 2)
    next_due = (
        next_recurring_due(source, schedule.due_at)
        if isinstance(source, RecurringTimerEventSource)
        and within_max_fires(source, following)
        else None
    )
    if (next_due is None) != (data.next_schedule_message_id is None):
        raise ValueError("event fire schedule reservation must match its renewal")
    tx.put(
        schedule.model_copy(
            update={"phase": SchedulePhase.FIRED, "fired_at": data.fired_at}
        )
    )
    if next_due is not None:
        arm_timer(
            tx,
            derive_event_schedule_id(target.subscription_id, following),
            next_due,
            EventTimerTarget(
                subscription_id=target.subscription_id, fire_ordinal=following
            ),
        )
    _fire(
        tx,
        record,
        EventFired(
            subscription_id=target.subscription_id,
            source=TimerEventValue(
                schedule_id=schedule.schedule_id,
                fired_at=data.fired_at,
                fire_ordinal=target.fire_ordinal,
            ),
            action=record.subscription.action,
            timer_due_at=next_due if isinstance(source, TimerCronSource) else None,
            last_firing=next_due is None,
        ),
        data.event_message_id,
        at=data.fired_at,
        source=event_source(),
    )


def record_external_fire(tx: ContextTransaction, data: RecordExternalEventFire) -> None:
    """Fire a file or webhook subscription for what arrived, if it matches."""

    record, value = subscription_row(tx, data.subscription_id), data.source
    if record.cancelled:
        raise ValueError(
            "event_commands.decide_record_external_event_fire: subscription "
            f"was cancelled; subscription_id={data.subscription_id!r}"
        )
    source = record.subscription.source
    if source.kind is not value.kind:
        raise ValueError("external fire source kind does not match subscription")
    if isinstance(value, WorkItemEventValue):
        raise ValueError("WorkItem events require a committed local transition")
    if isinstance(value, MessageEventValue):
        raise ValueError("Message events are claimed from the Inbox")
    if (
        isinstance(value, FileEventValue)
        and isinstance(source, FileEventSource)
        and (
            value.change not in source.changes
            or not any(fnmatch(value.path, pattern) for pattern in source.paths)
        )
    ):
        raise ValueError("file ingress does not match the subscription")
    webhook = isinstance(value, WebhookEventValue)
    # A webhook's delivery is a fact of the Instance's log. What causes a fact
    # of this Context is a fact of this Context.
    caused_by = None if webhook else data.instance_delivery_message_id
    if isinstance(value, WebhookEventValue) and isinstance(source, WebhookEventSource):
        if value.endpoint_id != source.endpoint_id:
            raise ValueError("webhook ingress endpoint does not match subscription")
        holds = _condition_holds(data.subscription_id, source, value)
        if isinstance(holds, EventSourceConditionFailed):
            tx.fact(
                data.event_message_id,
                EVENT_SOURCE_CONDITION_FAILED,
                holds,
                at=data.occurred_at,
                source=event_source(),
                caused_by=caused_by,
            )
            return
        if not holds:
            # The webhook is not what the subscription asked for.
            return
    _fire(
        tx,
        record,
        EventFired(
            subscription_id=data.subscription_id,
            source=value,
            action=record.subscription.action,
        ),
        data.event_message_id,
        at=data.occurred_at,
        source=event_source(
            MessageAuthority.EXTERNAL if webhook else MessageAuthority.RUNTIME
        ),
        caused_by=caused_by,
    )


def claim_message(tx: ContextTransaction, data: ClaimMessageForSubscription) -> None:
    """Take a received message for a subscription, before the model sees it."""

    entry = tx.get(INPUT, str(data.input_message_id))
    if entry is None or entry.claimed_by is not None or entry.ended:
        raise ContextCommandRefused("The input has already been taken")
    record, value = subscription_row(tx, data.subscription_id), data.value
    source = record.subscription.source
    if (
        record.status is not EventSubscriptionStatus.ACTIVE
        or not isinstance(source, MessageEventSource)
        or not source.matches(
            channel=value.channel, sender=value.sender, reply_to=value.reply_to
        )
    ):
        raise ContextCommandRefused("The subscription does not take this message")
    taken = InputClaim(
        kind=InputClaimKind.SUBSCRIPTION, consumer_id=str(data.subscription_id)
    )
    tx.put(entry.model_copy(update={"claimed_by": taken}))
    _fire(
        tx,
        record,
        EventFired(
            subscription_id=data.subscription_id,
            source=value,
            action=record.subscription.action,
            claimed_input=data.input_message_id,
        ),
        data.event_message_id,
        at=data.occurred_at,
        source=data.source,
        caused_by=data.input_message_id,
    )
    end_inputs(tx)


def fire_for_work(tx: ContextTransaction, value: WorkItemEventValue) -> None:
    """Fire each subscription to a WorkItem that just ended, once."""

    records = sorted(
        tx.where(SUBSCRIPTION, "source", EventSourceKind.WORK_ITEM.value),
        key=lambda record: str(record.subscription.subscription_id),
    )
    for record in records:
        source, subscription_id = (
            record.subscription.source,
            record.subscription.subscription_id,
        )
        if (
            not isinstance(source, WorkItemEventSource)
            or source.work_item_id != value.work_item_id
            or record.cancelled
            or record.fire_count
        ):
            continue
        _fire(
            tx,
            record,
            EventFired(
                subscription_id=subscription_id,
                source=value,
                action=record.subscription.action,
            ),
            MessageId(
                derive_intent_digest(
                    "event.work-item-terminal",
                    str(value.terminal_message_id),
                    str(subscription_id),
                )
            ),
            at=value.occurred_at,
            source=event_source(),
            caused_by=value.terminal_message_id,
        )


def dispatchable_firings(rows: RowReader) -> tuple[PendingEventFiring, ...]:
    """The firings whose code may start now, in the order they fired."""

    if context_of(rows).paused:
        return ()
    return tuple(
        firing
        for firing in rows.all(PENDING_FIRING)
        if subscription_row(rows, firing.subscription_id).hold is None
    )


def take_pending_firing(
    tx: ContextTransaction, submission: CodeRunSubmission
) -> MessageId | None:
    """Submit the code of a firing: it is pending no longer."""

    if submission.subscription_id is None:
        return None
    for firing in dispatchable_firings(tx):
        if (
            firing.subscription_id == submission.subscription_id
            and submission.code_run_id in firing.code_run_ids
            and submission.claimed_message_id == firing.claimed_message_id
        ):
            tx.delete(firing)
            return firing.message_id
    raise EventFiringDispatchRefused(
        "Event callback requires its eligible pending firing"
    )


def drop_unowned_firings(tx: ContextTransaction) -> None:
    """Discard firings whose subscription ended or has another function now.

    A held subscription keeps its firings for when it is resumed.
    """

    owner = tx.context.context_id
    for firing in tx.all(PENDING_FIRING):
        if not firing.matches(
            tx.get(SUBSCRIPTION, str(firing.subscription_id)), owner=owner
        ):
            tx.delete(firing)


def firing_chain(subscription_id: SubscriptionId) -> str:
    """The chain in which the failures of one subscription's firings add up."""

    return f"subscription:{subscription_id}"


def last_judged_firing(
    rows: RowReader, subscription_id: SubscriptionId
) -> CodeRunSettlement | None:
    """The latest firing that counted; `_firing_progress` says which do not."""

    chain = ("chain", firing_chain(subscription_id))
    before = None
    while page := rows.page(
        CODE_RUN_SETTLEMENT,
        RowPage(lookup=chain, before=before, limit=_JUDGED_PAGE, newest_first=True),
    ):
        before = page[-1][0]
        for _number, settlement in page:
            if settlement.progress is not None or settlement.progress_limited:
                return settlement
    return None


def hold_subscription(
    tx: ContextTransaction,
    subscription_id: SubscriptionId,
    *,
    reason: SubscriptionHoldReason,
) -> None:
    """Pause a subscription. Resuming it arms its next regular time.

    An unknown effect replaces failures as the reason: a person checks it first.
    """

    record = tx.get(SUBSCRIPTION, str(subscription_id))
    if (
        record is None
        or record.cancelled
        or record.hold in {reason, SubscriptionHoldReason.OUTCOME_UNKNOWN}
    ):
        return
    tx.put(record.model_copy(update={"hold": reason}))
    for schedule in pending_timers(tx, subscription_id):
        disarm(tx, schedule, ScheduleCancelReason.OWNER_CANCELLED)


def _condition_holds(
    subscription_id: SubscriptionId,
    source: WebhookEventSource,
    value: WebhookEventValue,
) -> bool | EventSourceConditionFailed:
    """Whether a webhook meets the subscription's condition, or why it cannot say."""

    if source.condition is None:
        return True
    evaluated = evaluate_condition(
        source.condition,
        {
            "webhook": {
                "event_name": value.event_name,
                "allowed_headers": {
                    header.name: header.value for header in value.headers
                },
                "payload": value.payload,
            }
        },
    )
    if not isinstance(evaluated, Failure):
        return evaluated.unwrap()
    failure = evaluated.failure()
    return EventSourceConditionFailed(
        subscription_id=subscription_id,
        source=value,
        reason=failure.reason,
        detail=clip_cell(failure.detail, MESSAGE_PREVIEW_CHARS),
    )


FIRING_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    FIRE_EVENT_TIMER: row_command(FireEventTimer, fire_timer),
    RECORD_EXTERNAL_EVENT_FIRE: row_command(
        RecordExternalEventFire, record_external_fire
    ),
    CLAIM_MESSAGE_FOR_SUBSCRIPTION: row_command(
        ClaimMessageForSubscription, claim_message
    ),
}


__all__ = [
    "FIRING_COMMANDS",
    "arm_timer",
    "disarm",
    "dispatchable_firings",
    "drop_unowned_firings",
    "due_timer",
    "event_source",
    "fire_for_work",
    "hold_subscription",
    "pending_timers",
    "subscription_row",
    "take_pending_firing",
]
