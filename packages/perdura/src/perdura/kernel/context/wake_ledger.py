"""Why each Inference of a Context was admitted and what it then did.

One row per Inference, derived from the recorded admissions, turns, CodeRuns
and Operations, and from the logged Messages the admissions claimed. It is an
operator report on a connection of its own: it goes through the whole history,
and no runtime path asks it.

An external event is what reached the Context from outside its own work: a
message from a person or another Agent, a delegation's result, a subscription
event or a timer. The model calls of an Inference belong to the events it
claimed; one that claimed none inherits those of the Inference whose work it
goes on with.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from statistics import median

from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.observability import FailedModelCallsView
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import EventSourceKind
from perdura.abi.plugin.provider import CostBasis
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeRunRecord,
    InferenceAdmission,
    InferencePhase,
    inference_public_id,
)
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.projections import readable_occurrence
from perdura.kernel.context.events.source_failure import SOURCE_FAILURE_MESSAGE_NAMES
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    INFERENCE,
    INPUT,
    MESSAGE,
    OPERATION,
    context_of,
)
from perdura.kernel.delivery.sends import send_of
from perdura.kernel.execution.usage import RecordedRequest, UsageTally
from perdura.kernel.inbox.claims import find_input, is_opening_input
from perdura.kernel.inbox.input_kinds import logged_input_kind
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.row_pages import each
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel, ConfigDict, JsonValue

_CONTEXT_EDITED = "context.edited"
_MAINTENANCE_DUE = "maintenance_due"
_SEND_OPERATIONS = frozenset(
    {
        ContextHostOperation.SEND.value,
        ContextHostOperation.DELEGATE.value,
        ChannelOperation.SEND.value,
        "email.send",
    }
)
_WORK_CHANGES = frozenset(
    {
        WorkOperation.CREATE.value,
        WorkOperation.START.value,
        WorkOperation.UPDATE.value,
        WorkOperation.COMPLETE.value,
        WorkOperation.CANCEL.value,
        ContextHostOperation.DELEGATE.value,
    }
)
_DELEGATION_RESULTS = frozenset(
    {
        "work.delegation_settled",
        "work.delegation_owner_lost",
        "work.delegation_owner_stopped",
        "handle.ready",
        "context.result_delivered",
        "context.agent_not_created",
    }
)


class EventCategory(StrEnum):
    USER_MESSAGE = "user_message"
    AGENT_MESSAGE = "agent_message"
    DELEGATED_REQUEST = "delegated_request"
    DELEGATION_RESULT = "delegation_result"
    SUBSCRIPTION = "subscription_event"
    TIMER = "timer"


@dataclass(frozen=True, slots=True)
class LoggedMessage:
    """One committed Message as the log holds it."""

    name: str
    body: JsonValue


class ClaimedInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    name: str | None
    kind: str | None
    event: EventCategory | None = None


class WakeRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_id: str
    admitted_at: OccurredAt
    settled_at: OccurredAt | None
    phase: str
    reasons: tuple[str, ...]
    inputs: tuple[ClaimedInput, ...]
    code_runs: int
    messages_sent: int
    work_changes: int
    context_edits: int
    # Succeeded without submitting code, sending, changing work or editing.
    empty: bool
    # Every provider call, failed ones included, and so in the sums below.
    model_calls: int
    failed_calls: FailedModelCallsView
    input_tokens: int
    output_tokens: int
    total_cost: float | None


@dataclass(frozen=True)
class WakeLedger:
    """One Context's rows in a window, oldest first, and its events' calls."""

    rows: tuple[WakeRow, ...]
    # Each external event claimed in the window: its category and the model
    # calls it caused. An Inference claiming several shares its calls evenly.
    events: tuple[tuple[EventCategory, float], ...]
    calls_without_event: float
    calls_for_earlier_events: float


class WakeSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    inferences: int
    succeeded: int
    empty: int
    empty_share: float | None
    model_calls: int
    failed_model_calls: int
    events: int
    events_by_category: dict[EventCategory, int]
    model_calls_per_event: float | None
    median_model_calls_per_event: float | None
    max_model_calls_per_event: float | None
    model_calls_without_event: float
    model_calls_for_earlier_events: float


def _input_id(rows: RowReader, message_id: MessageId) -> MessageId:
    """The Inbox id of an input that may be named by its id in its own store."""

    entry = find_input(rows, message_id)
    return message_id if entry is None else entry.message_id


def _claimed_ids(
    rows: RowReader, admission: InferenceAdmission
) -> tuple[MessageId, ...]:
    return tuple(
        dict.fromkeys(
            _input_id(rows, item)
            for item in (
                admission.origin.input_message_id,
                *admission.additional_input_ids,
            )
        )
    )


def _edit_message_id(record: CodeRunRecord) -> MessageId | None:
    """The id a CodeRun's context edit is logged under, if it made one."""

    settled = record.settled_message_id
    return None if settled is None else derive_message_id(CommandId(str(settled)), 1)


def wake_message_ids(rows: RowReader) -> tuple[MessageId, ...]:
    """The logged Messages the ledger of this Context reads."""

    return tuple(
        dict.fromkeys(
            (
                *(
                    identity
                    for admission in each(rows, INFERENCE)
                    for identity in _claimed_ids(rows, admission)
                ),
                *(
                    identity
                    for record in each(rows, CODE_RUN_RECORD)
                    if (identity := _edit_message_id(record)) is not None
                ),
            )
        )
    )


def _sender_category(rows: RowReader, message_id: MessageId) -> EventCategory | None:
    context = context_of(rows)
    parent = context.parent_context_id
    item = rows.get(INPUT, str(message_id))
    # A person's message can name this Context as its source; another Agent's
    # names its own.
    if (
        item is not None
        and item.source_context_id is not None
        and item.source_context_id != context.context_id
    ):
        return (
            EventCategory.DELEGATED_REQUEST
            if item.source_context_id == parent
            else EventCategory.AGENT_MESSAGE
        )
    posted = rows.get(MESSAGE, str(message_id))
    if posted is None:
        return EventCategory.USER_MESSAGE
    sender = posted.sender_endpoint_id
    if sender == context_endpoint_id(context.context_id):
        return None
    if parent is not None and sender == context_endpoint_id(parent):
        return EventCategory.DELEGATED_REQUEST
    return EventCategory.USER_MESSAGE


def _classify(
    rows: RowReader, message_id: MessageId, logged: LoggedMessage | None
) -> ClaimedInput:
    name = None if logged is None else parse_message_name(logged.name)
    body = logged.body if logged is not None and isinstance(logged.body, dict) else {}
    settled = (
        rows.get(CODE_RUN_SETTLEMENT, str(body.get("code_run_id")))
        if name == CODE_RUN_SETTLED
        else None
    )
    kind = (
        None
        if name is None
        else logged_input_kind(name, None if settled is None else settled.outcome)
    )
    event: EventCategory | None = None
    requester = (
        EventCategory.USER_MESSAGE
        if context_of(rows).parent_context_id is None
        else EventCategory.DELEGATED_REQUEST
    )
    if is_opening_input(rows, message_id):
        kind, event = "message", requester
    elif name == CONTEXT_METADATA_CHANGED:
        event = requester
    elif name in {MESSAGE_POSTED, CONTEXT_MESSAGE_RECEIVED}:
        event = _sender_category(rows, message_id)
    elif name in _DELEGATION_RESULTS:
        event = EventCategory.DELEGATION_RESULT
    elif name == "work.cancel_requested":
        event = EventCategory.DELEGATED_REQUEST
    elif name == "event.timer_missed":
        event = EventCategory.TIMER
    elif name == "event.fired":
        occurred = readable_occurrence(rows, message_id)
        event = (
            EventCategory.TIMER
            if isinstance(occurred, EventOccurrence)
            and occurred.source.kind is EventSourceKind.TIMER
            else EventCategory.SUBSCRIPTION
        )
    elif name in SOURCE_FAILURE_MESSAGE_NAMES:
        event = EventCategory.SUBSCRIPTION
    return ClaimedInput(message_id=message_id, name=name, kind=kind, event=event)


def _predecessors(
    rows: RowReader,
    admission: InferenceAdmission,
    inputs: tuple[ClaimedInput, ...],
    messages: Mapping[MessageId, LoggedMessage],
) -> Iterable[OperationId]:
    """The Inferences whose work this one goes on with."""

    if admission.continued_from is not None:
        yield admission.continued_from
    for claimed in inputs:
        logged = messages.get(claimed.message_id)
        if logged is None or not isinstance(logged.body, dict):
            continue
        body = logged.body
        code_run_id: JsonValue = None
        if claimed.name in {CODE_RUN_SETTLED, CODE_RUN_STILL_RUNNING}:
            code_run_id = body.get("code_run_id")
        elif claimed.name in CALL_END_MESSAGE_NAMES:
            send = send_of(rows.get(OPERATION, str(body.get("operation_id"))))
            if send is not None:
                posted = rows.get(MESSAGE, str(send.message_id))
                code_run_id = None if posted is None else posted.code_run_id
        elif claimed.name == INFERENCE_CONTEXT_FULL:
            origin = body.get("inference_origin")
            if isinstance(origin, dict):
                yield OperationId(str(origin.get("operation_id")))
        if isinstance(code_run_id, str):
            record = rows.get(CODE_RUN_RECORD, code_run_id)
            if record is not None and record.inference_id is not None:
                yield record.inference_id


def wake_ledger(
    rows: RowReader,
    messages: Mapping[MessageId, LoggedMessage],
    requests: Iterable[RecordedRequest],
    *,
    since: float | None = None,
) -> WakeLedger:
    """One entry for every Inference admitted since `since`.

    `messages` holds the logged Messages `wake_message_ids` names, and
    `requests` every model request the Context recorded.
    """

    by_inference: dict[OperationId, list[CodeRunRecord]] = {}
    by_run: dict[str, list[CodeRunRecord]] = {}
    for record in each(rows, CODE_RUN_RECORD):
        if record.inference_id is not None:
            by_inference.setdefault(record.inference_id, []).append(record)
        elif record.run_id is not None:
            by_run.setdefault(str(record.run_id), []).append(record)
    posted = Counter(
        item.code_run_id for item in each(rows, MESSAGE) if item.code_run_id is not None
    )
    spent: defaultdict[InferenceAddress, UsageTally] = defaultdict(UsageTally)
    for request in requests:
        spent[request.inference_id].add_calls(request.calls)
    causes: dict[OperationId, tuple[MessageId, ...]] = {}
    categories: dict[MessageId, EventCategory] = {}
    events: dict[MessageId, float] = {}
    entries: list[WakeRow] = []
    context_id = context_of(rows).context_id
    without_event = 0.0
    earlier_events = 0.0
    for admission in sorted(
        each(rows, INFERENCE), key=lambda item: float(item.admitted_at)
    ):
        identity = admission.origin.operation_id
        inputs = tuple(
            _classify(rows, message_id, messages.get(message_id))
            for message_id in _claimed_ids(rows, admission)
        )
        if admission.maintenance:
            # Its wake names what made it due; it answers no event.
            inputs = tuple(
                item.model_copy(update={"kind": _MAINTENANCE_DUE, "event": None})
                for item in inputs
            )
        direct = tuple(item.message_id for item in inputs if item.event is not None)
        for item in inputs:
            if item.event is not None:
                categories.setdefault(item.message_id, item.event)
        causes[identity] = direct or tuple(
            dict.fromkeys(
                cause
                for predecessor in _predecessors(rows, admission, inputs, messages)
                for cause in causes.get(predecessor, ())
            )
        )
        if since is not None and float(admission.admitted_at) < since:
            continue
        spend = spent[inference_public_id(admission.origin)].spend()
        calls, usage = spend.model_calls, spend.usage
        for message_id in direct:
            events.setdefault(message_id, 0.0)
        if not causes[identity]:
            without_event += calls
        for cause in causes[identity]:
            share = calls / len(causes[identity])
            if cause in events:
                events[cause] += share
            else:
                earlier_events += share
        records = (
            *by_inference.get(identity, ()),
            *(
                ()
                if admission.origin.run_id is None
                else by_run.get(str(admission.origin.run_id), ())
            ),
        )
        operations = tuple(
            operation.request.name
            for record in records
            if record.claim_id is not None
            for operation in rows.where(OPERATION, "claim", str(record.claim_id))
            if operation.outcome is OperationOutcome.SUCCEEDED
        )
        sent = max(
            sum(posted[str(record.code_run_id)] for record in records),
            sum(name in _SEND_OPERATIONS for name in operations),
        )
        changed = sum(name in _WORK_CHANGES for name in operations)
        edits = sum(
            (logged := messages.get(edit)) is not None
            and logged.name == _CONTEXT_EDITED
            for record in records
            if (edit := _edit_message_id(record)) is not None
        )
        lifecycle = admission.lifecycle
        entries.append(
            WakeRow(
                context_id=context_id,
                inference_id=str(inference_public_id(admission.origin)),
                admitted_at=admission.admitted_at,
                settled_at=None if lifecycle is None else lifecycle.settled_at,
                phase="unknown" if lifecycle is None else lifecycle.phase.value,
                reasons=tuple(sorted({item.kind for item in inputs if item.kind})),
                inputs=inputs,
                code_runs=len(records),
                messages_sent=sent,
                work_changes=changed,
                context_edits=edits,
                empty=lifecycle is not None
                and lifecycle.phase is InferencePhase.SUCCEEDED
                and not (records or sent or changed or edits),
                model_calls=calls,
                failed_calls=spend.failed,
                input_tokens=usage.input_tokens or 0,
                output_tokens=usage.output_tokens or 0,
                total_cost=None
                if usage.cost_basis is CostBasis.NONE
                else usage.total_cost,
            )
        )
    return WakeLedger(
        rows=tuple(entries),
        events=tuple((categories[key], calls) for key, calls in events.items()),
        calls_without_event=without_event,
        calls_for_earlier_events=earlier_events,
    )


def summarize_wakes(ledgers: Iterable[WakeLedger]) -> WakeSummary:
    """The totals of these Contexts' rows and events."""

    held = tuple(ledgers)
    rows = tuple(row for ledger in held for row in ledger.rows)
    events = tuple(event for ledger in held for event in ledger.events)
    per_event = tuple(calls for _, calls in events)
    succeeded = sum(row.phase == InferencePhase.SUCCEEDED.value for row in rows)
    empty = sum(row.empty for row in rows)
    return WakeSummary(
        inferences=len(rows),
        succeeded=succeeded,
        empty=empty,
        empty_share=empty / succeeded if succeeded else None,
        model_calls=sum(row.model_calls for row in rows),
        failed_model_calls=sum(row.failed_calls.call_count for row in rows),
        events=len(events),
        events_by_category=dict(Counter(category for category, _ in events)),
        model_calls_per_event=sum(per_event) / len(per_event) if per_event else None,
        median_model_calls_per_event=median(per_event) if per_event else None,
        max_model_calls_per_event=max(per_event, default=None),
        model_calls_without_event=sum(item.calls_without_event for item in held),
        model_calls_for_earlier_events=sum(
            item.calls_for_earlier_events for item in held
        ),
    )


__all__ = [
    "ClaimedInput",
    "EventCategory",
    "LoggedMessage",
    "WakeLedger",
    "WakeRow",
    "WakeSummary",
    "summarize_wakes",
    "wake_ledger",
    "wake_message_ids",
]
