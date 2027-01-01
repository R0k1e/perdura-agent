"""Fire a subscription: count the firing, and hand it to the one who acts on it.

A firing is one fact. In the same transaction it is counted on its
subscription and goes to one consumer: the subscription's function, for which
its occurrence waits until that code is submitted, or the model of the owning
Context, as an input. A message a subscription takes is claimed there
too, so nobody else answers it.
"""

from __future__ import annotations

from collections.abc import Iterator
from fnmatch import fnmatch
from itertools import islice
from typing import NamedTuple

from perdura.abi.execution.done_when import evaluate_condition
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.syscall import OperationOutcome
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
    EventSourceValue,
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
    CodeRunId,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunSubmission,
    UnreadableRow,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.commands import (
    next_recurring_due,
    within_max_fires,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
)
from perdura.kernel.context.events.models import (
    EventActionId,
    EventFired,
    EventSourceConditionFailed,
    EventSubscriptionRecord,
)
from perdura.kernel.context.events.occurrences import (
    EventFiringDispatchRefused,
    EventOccurrence,
    SourceRefusal,
)
from perdura.kernel.context.events.subscription_reads import (
    readable_subscription,
    sound_subscription,
    sound_subscriptions,
)
from perdura.kernel.context.open_code import open_code_runs
from perdura.kernel.context.routing import (
    CLAIM_MESSAGE_FOR_SUBSCRIPTION,
    ClaimMessageForSubscription,
)
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    EVENT_ACTION,
    EVENT_OCCURRENCE,
    INPUT,
    SUBSCRIPTION,
    ContextTransaction,
    context_of,
)
from perdura.kernel.inbox.claims import (
    receive_own_fact,
    take_past_agent,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.messaging.message_log import StoredRowInvalid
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
# Occurrences read at a time to find those whose code may start.
_WAITING_PAGE = 64
_WAITING = RowPage(lookup=EVENT_OCCURRENCE.unfinished)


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
    """The subscription a Command acts on; a damaged one refuses the Command."""

    record = readable_subscription(rows, subscription_id)
    if record is None:
        raise KeyError(
            f"Event subscription does not exist; subscription_id={subscription_id!r}"
        )
    if isinstance(record, StoredRowInvalid):
        raise ContextCommandRefused(
            f"The subscription is stored damaged: {record}"
        ) from record
    return record


def due_timer(
    rows: RowReader, schedule_id: ScheduleId, at: OccurredAt, *, needs: str
) -> tuple[EventSubscriptionRecord, TimerEventSource, OccurredAt]:
    """The subscription that waits for this occurrence, and its time, now past."""

    schedule = RowPage(lookup=("schedule", str(schedule_id)))
    waiting = rows.readable(SUBSCRIPTION, schedule)
    if not waiting:
        raise ValueError(f"{needs} a timer that waits for it")
    ((_number, record),) = waiting
    if isinstance(record, StoredRowInvalid):
        raise ContextCommandRefused(
            f"The timer is stored damaged: {record}"
        ) from record
    source, due = record.subscription.source, record.waits_until
    if not isinstance(source, TimerEventSource) or due is None:
        raise ValueError(f"{needs} a timer subscription")
    if at < due:
        raise ValueError("event timer schedule is not due")
    return record, source, due


def _fire(
    tx: ContextTransaction,
    record: EventSubscriptionRecord,
    value: EventSourceValue,
    message_id: MessageId,
    *,
    at: OccurredAt,
    source: MessageSource,
    caused_by: MessageId | None = None,
    timer_due_at: OccurredAt | None = None,
    last_firing: bool = False,
    claimed_input: MessageId | None = None,
    skip_action: bool = False,
) -> None:
    """Count one firing and give it to the function, or else to the model."""

    subscription_id = record.subscription.subscription_id

    if record.status is not EventSubscriptionStatus.ACTIVE:
        raise ValueError(
            "event fire requires a subscription that was not cancelled; "
            f"subscription_id={subscription_id!r}"
        )
    counted = record.model_copy(
        update={"fire_count": record.fire_count + 1, "last_fired_at": at}
    )
    owner = tx.context.context_id
    occurrence = EventOccurrence(
        message_id=message_id,
        subscription_id=subscription_id,
        occurred_at=at,
        source=value,
        action=record.subscription.action,
    )
    waits = occurrence.runs_for(counted, owner=owner)
    if waits and skip_action:
        counted = counted.model_copy(
            update={"commands": counted.commands.skipped_one()}
        )
        waits = False
    tx.put(counted)
    tx.put(occurrence.model_copy(update={"waits": waits}))
    fired = EventFired(
        subscription_id=subscription_id,
        runs_code=occurrence.action is not None,
        timer_due_at=timer_due_at,
        last_firing=last_firing,
        claimed_input=claimed_input,
    )
    tx.fact(
        message_id,
        EVENT_FIRED,
        fired,
        at=at,
        source=source,
        caused_by=caused_by,
    )
    if occurrence.action is None and record.subscription.owner_context_id == owner:
        receive_own_fact(tx, fired)


def fire_timer(tx: ContextTransaction, data: FireEventTimer) -> None:
    """Fire a timer at its time, and wait for its next regular one."""

    record, source, due = due_timer(
        tx, data.schedule_id, data.fired_at, needs="event timer fire requires"
    )
    ordinal = FireOrdinal(record.fire_count + 1)
    next_due = (
        next_recurring_due(source, due)
        if isinstance(source, RecurringTimerEventSource)
        and within_max_fires(source, FireOrdinal(ordinal + 1))
        else None
    )
    skip_action = any(
        tx.found_by(EVENT_OCCURRENCE, number, "subscription")
        == record.subscription.subscription_id
        for number, _key in tx.keys(EVENT_OCCURRENCE, *EVENT_OCCURRENCE.unfinished)
    )
    _fire(
        tx,
        record.model_copy(update={"due_at": next_due}),
        TimerEventValue(
            schedule_id=data.schedule_id,
            fired_at=data.fired_at,
            fire_ordinal=ordinal,
        ),
        data.event_message_id,
        at=data.fired_at,
        source=event_source(),
        timer_due_at=next_due if isinstance(source, TimerCronSource) else None,
        last_firing=next_due is None,
        skip_action=skip_action,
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
        holds = _condition_holds(source, value)
        if isinstance(holds, SourceRefusal):
            tx.put(
                EventOccurrence(
                    message_id=data.event_message_id,
                    subscription_id=data.subscription_id,
                    occurred_at=data.occurred_at,
                    source=value,
                    refused=holds,
                )
            )
            tx.fact(
                data.event_message_id,
                EVENT_SOURCE_CONDITION_FAILED,
                EventSourceConditionFailed(subscription_id=data.subscription_id),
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
        value,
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
    take_past_agent(tx, entry, taken)
    _fire(
        tx,
        record,
        value,
        data.event_message_id,
        at=data.occurred_at,
        source=data.source,
        caused_by=data.input_message_id,
        claimed_input=data.input_message_id,
    )


def fire_for_work(tx: ContextTransaction, value: WorkItemEventValue) -> None:
    """Fire each subscription to a WorkItem that just ended, once."""

    records = sorted(
        sound_subscriptions(
            tx, RowPage(lookup=("source", EventSourceKind.WORK_ITEM.value))
        ),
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
            value,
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


class WaitingFiring(NamedTuple):
    """A firing whose code still has to start, or the damage of its row."""

    firing: EventOccurrence | StoredRowInvalid
    record: EventSubscriptionRecord


def _busy_subscriptions(rows: RowReader) -> set[SubscriptionId]:
    """Only a firing's action occupies its subscription, not a damage report."""

    return {
        code.subscription_id
        for code in open_code_runs(rows)
        if code.subscription_id is not None and code.event_action is not None
    }


def waiting_firings(rows: RowReader) -> Iterator[WaitingFiring]:
    """The firings whose code still has to start, in the order they fired.

    A paused subscription keeps its firings until it is resumed, and they are
    passed over. So are those of a damaged subscription, and one that no longer
    runs for its subscription: it was damaged when that ended or got another
    function.
    """

    owner = context_of(rows).context_id
    busy = _busy_subscriptions(rows)
    records: dict[SubscriptionId, EventSubscriptionRecord | None] = {}
    after = None
    while page := rows.readable(
        EVENT_OCCURRENCE,
        RowPage(lookup=EVENT_OCCURRENCE.unfinished, after=after, limit=_WAITING_PAGE),
    ):
        after = page[-1][0]
        for number, firing in page:
            if isinstance(firing, StoredRowInvalid):
                record = subscription_of_damaged(rows, number)
                runs = record is not None and not record.cancelled
            else:
                identity = firing.subscription_id
                if identity not in records:
                    records[identity] = sound_subscription(rows, identity)
                record = records[identity]
                runs = firing.runs_for(record, owner=owner)
            if record is not None and runs and record.hold is None:
                if isinstance(firing, EventOccurrence) and firing.serial:
                    if firing.subscription_id in busy:
                        continue
                    busy.add(firing.subscription_id)
                yield WaitingFiring(firing, record)


def a_firing_waits(rows: RowReader) -> bool:
    """Whether a firing may still run, of a paused subscription too.

    A damaged one of a subscription that ended never does.
    """

    after = None
    while page := rows.readable(
        EVENT_OCCURRENCE, _WAITING._replace(after=after, limit=1)
    ):
        ((after, firing),) = page
        if isinstance(firing, EventOccurrence):
            return True
        owner = subscription_of_damaged(rows, after)
        if owner is not None and not owner.cancelled:
            return True
    return False


def subscription_of_damaged(
    rows: RowReader, number: int
) -> EventSubscriptionRecord | None:
    """The subscription of a damaged firing, which only its lookup still names."""

    owner = rows.found_by(EVENT_OCCURRENCE, number, "subscription")
    return None if owner is None else sound_subscription(rows, owner)


def startable_firings(rows: RowReader, *, limit: int) -> tuple[WaitingFiring, ...]:
    """The oldest firings whose code may start now."""

    if context_of(rows).paused:
        return ()
    return tuple(islice(waiting_firings(rows), limit))


def take_pending_firing(
    tx: ContextTransaction, submission: CodeRunSubmission
) -> MessageId | None:
    """Submit the code of a firing, which waits no longer, and name its fact."""

    if submission.subscription_id is None:
        return None
    named = RowPage(lookup=("code_run", str(submission.code_run_id)))
    for _number, firing in tx.readable(EVENT_OCCURRENCE, named):
        if (
            isinstance(firing, EventOccurrence)
            and firing.waits
            and firing.subscription_id == submission.subscription_id
            and firing.claimed_message_id == submission.claimed_message_id
            and firing.action == submission.event_action
            and not tx.context.paused
            and (record := sound_subscription(tx, firing.subscription_id)) is not None
            and record.hold is None
            and (
                not firing.serial
                or firing.subscription_id not in _busy_subscriptions(tx)
            )
        ):
            tx.put(firing.model_copy(update={"waits": False}))
            return firing.message_id
    raise EventFiringDispatchRefused(
        "Event callback requires its eligible pending firing"
    )


def pause_unreadable(
    tx: ContextTransaction, submission: CodeRunSubmission, row: UnreadableRow
) -> None:
    """Pause a subscription that needs a damaged row; its firings keep waiting.

    A firing whose code was submitted and has not begun waits again. One whose
    own row is damaged is stopped by that alone, and this code only tells its
    Agent. Refused when the subscription changed since the row was read.
    """

    record = (
        None
        if submission.subscription_id is None
        else readable_subscription(tx, submission.subscription_id)
    )
    if isinstance(record, StoredRowInvalid):
        if tx.context.paused or row.kind != SUBSCRIPTION.name:
            raise EventFiringDispatchRefused("The subscription is stored damaged")
        return
    if (
        record is None
        or row.kind == SUBSCRIPTION.name
        or record.cancelled
        or (row.kind == EVENT_ACTION.name and record.subscription.action != row.key)
        or not (
            _wait_again(tx, record.subscription.subscription_id, row)
            or (record.hold is None and not tx.context.paused)
        )
    ):
        raise EventFiringDispatchRefused("The subscription no longer needs this row")
    if record.hold is None:
        tx.put(
            record.model_copy(update={"hold": SubscriptionHoldReason.RECORD_UNREADABLE})
        )


def _wait_again(
    tx: ContextTransaction, subscription_id: SubscriptionId, row: UnreadableRow
) -> bool:
    """Take back the submitted code that calls a damaged function; whether any was.

    Code that began read its function before, and code asked to stop ends.
    """

    if row.kind != EVENT_ACTION.name:
        return False
    taken = False
    for submission in open_code_runs(tx):
        code_run = str(submission.code_run_id)
        record = tx.get(CODE_RUN_RECORD, code_run)
        if (
            submission.subscription_id != subscription_id
            or submission.event_action != row.key
            or record is None
            or record.claim_id is not None
            or record.cancel_reason is not None
        ):
            continue
        for _number, firing in tx.readable(
            EVENT_OCCURRENCE, RowPage(lookup=("code_run", code_run))
        ):
            if isinstance(firing, EventOccurrence):
                tx.put(firing.model_copy(update={"waits": True}))
                tx.delete(submission, record)
                taken = True
    return taken


def hand_over_firings(
    tx: ContextTransaction, subscription_id: SubscriptionId, action: EventActionId
) -> None:
    """Let the waiting firings of a subscription run its new function."""

    for _number, firing in tx.readable(EVENT_OCCURRENCE, _WAITING):
        if (
            isinstance(firing, EventOccurrence)
            and firing.subscription_id == subscription_id
        ):
            tx.put(firing.model_copy(update={"action": action}))


def drop_unowned_firings(tx: ContextTransaction) -> None:
    """Let no firing wait whose subscription ended or has another function now.

    A held subscription keeps its firings for when it is resumed, and one that is
    stored damaged for when it is repaired. A damaged firing stays as it is, and
    one of a cancelled subscription is passed over.
    """

    owner = tx.context.context_id
    for _number, firing in tx.readable(EVENT_OCCURRENCE, _WAITING):
        if not isinstance(firing, EventOccurrence):
            continue
        record = readable_subscription(tx, firing.subscription_id)
        if not isinstance(record, StoredRowInvalid) and not firing.runs_for(
            record, owner=owner
        ):
            tx.put(firing.model_copy(update={"waits": False}))
            if record is not None:
                tx.put(
                    record.model_copy(
                        update={"commands": record.commands.skipped_one()}
                    )
                )


def firing_outcome(outcome: CodeRunOutcome) -> OperationOutcome:
    if outcome is CodeRunOutcome.INTERRUPTED:
        return OperationOutcome.OUTCOME_UNKNOWN
    if outcome is CodeRunOutcome.NEEDS_DECISION:
        return OperationOutcome.SUCCEEDED
    return OperationOutcome(outcome.value)


def record_firing_end(
    tx: ContextTransaction, code: CodeRunRecord, outcome: CodeRunOutcome, at: OccurredAt
) -> None:
    if code.subscription_id is None or code.fired_message_id is None:
        return
    record = sound_subscription(tx, code.subscription_id)
    firing = tx.get(EVENT_OCCURRENCE, str(code.fired_message_id))
    if record is None or firing is None:
        return
    duration = (
        None if code.started_at is None else max(0, (at - code.started_at) * 1000)
    )
    totals = record.commands.ended(
        firing.occurred_at, firing_outcome(outcome), duration
    )
    tx.put(record.model_copy(update={"commands": totals}))


def firing_chain(subscription_id: SubscriptionId) -> str:
    """The chain in which the failures of one subscription's firings add up."""

    return f"subscription:{subscription_id}"


def _settled_firings(
    rows: RowReader, subscription_id: SubscriptionId
) -> Iterator[tuple[int, CodeRunSettlement]]:
    """The firings of a subscription that ended, the last to end first."""

    chain = ("chain", firing_chain(subscription_id))
    before = None
    while page := rows.page(
        CODE_RUN_SETTLEMENT,
        RowPage(lookup=chain, before=before, limit=_JUDGED_PAGE, newest_first=True),
    ):
        before = page[-1][0]
        yield from page


def last_judged_firing(
    rows: RowReader, subscription_id: SubscriptionId
) -> CodeRunSettlement | None:
    """The latest firing that counted; `_firing_progress` says which do not."""

    return next(
        (
            settlement
            for _number, settlement in _settled_firings(rows, subscription_id)
            if settlement.progress is not None or settlement.progress_limited
        ),
        None,
    )


def ran_beside_a_pause(
    rows: RowReader, subscription_id: SubscriptionId, code_run_id: CodeRunId
) -> bool:
    """Whether the code of a firing began before its subscription last paused.

    It belongs to the series that the pause ended, also after a resume. No code
    of a paused subscription begins, and a settlement says each pause, so the
    order in which the two rows were put says it. A firing that waited through the
    pause begins after it and counts.
    """

    if (record := readable_subscription(rows, subscription_id)) is None:
        return False
    if isinstance(record, StoredRowInvalid) or record.hold is not None:
        # An upgraded store holds its settlements before its open CodeRuns.
        return True
    began = rows.number(CODE_RUN, str(code_run_id))
    if began is None:
        return False
    for number, settlement in _settled_firings(rows, subscription_id):
        if number < began:
            return False
        if settlement.progress_limited:
            return True
    return False


def hold_subscription(
    tx: ContextTransaction,
    subscription_id: SubscriptionId,
    *,
    reason: SubscriptionHoldReason,
) -> None:
    """Pause a subscription. Resuming it waits for its next regular time.

    An unknown effect replaces failures as the reason: a person checks it first.
    """

    record = sound_subscription(tx, subscription_id)
    if (
        record is None
        or record.cancelled
        or record.hold in {reason, SubscriptionHoldReason.OUTCOME_UNKNOWN}
    ):
        return
    tx.put(record.model_copy(update={"hold": reason}))


def _condition_holds(
    source: WebhookEventSource, value: WebhookEventValue
) -> bool | SourceRefusal:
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
    return SourceRefusal(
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
    "WaitingFiring",
    "a_firing_waits",
    "drop_unowned_firings",
    "due_timer",
    "event_source",
    "fire_for_work",
    "hand_over_firings",
    "hold_subscription",
    "last_judged_firing",
    "pause_unreadable",
    "ran_beside_a_pause",
    "startable_firings",
    "subscription_of_damaged",
    "subscription_row",
    "take_pending_firing",
    "waiting_firings",
]
