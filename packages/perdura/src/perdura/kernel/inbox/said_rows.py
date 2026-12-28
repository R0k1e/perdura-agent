"""What an input says to the model, read from a Context's rows."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import NamedTuple

from perdura.abi.json import JsonObject
from perdura.abi.notice.data_plane_observation import AgentDataPlaneHandleObservation
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.events import (
    EventSourceValue,
    SubscriptionId,
    event_firing_facts,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CODE_RUN_SETTLED, CodeRunId
from perdura.kernel.context.events.messages import EVENT_FIRED, EVENT_TIMER_MISSED
from perdura.kernel.context.events.models import EventFired, EventTimerMissed
from perdura.kernel.context.events.projections import (
    readable_occurrence,
    subscription_ended_by,
)
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.rows import (
    MESSAGE,
    NAMESPACE_VIEW,
    OPERATION,
    context_of,
    latest,
)
from perdura.kernel.context.settled_code import settlement_of
from perdura.kernel.execution.captured_file_operations import files_settled_by
from perdura.kernel.inbox.claims import input_message
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES, SyscallEnded
from perdura.primitive.identities import MessageId
from pydantic import JsonValue

_SAID_OF_AN_END = (
    "operation_id",
    "result",
    "error",
    "shell_execution",
    "value_ref",
    "sources",
)


class SaidInput(NamedTuple):
    """An input as the model reads it: the kind of Message and what it holds."""

    name: MessageName
    body: JsonValue
    # The body for no reader in particular, when the reader decides some of it.
    plain: Callable[[], JsonObject] | None = None

    @property
    def fact(self) -> JsonValue:
        """What the input states whoever reads it."""

        return self.body if self.plain is None else self.plain()


class InputReader(NamedTuple):
    """What of the Agent that reads an input decides how some of it is written."""

    timezone_name: str | None = None
    # The Handles it holds; without them they are read from its namespace.
    handles: tuple[AgentDataPlaneHandleObservation, ...] | None = None


def what_input_says(
    rows: RowReader, entry: InboxEntry, reader: InputReader | None = None
) -> SaidInput:
    """What an input says: what it names is read from its row."""

    by_row = _SAID_BY_ITS_ROW.get(entry.name)
    if by_row is None:
        return SaidInput(entry.name, entry.body)
    return by_row(rows, entry, reader or InputReader())


def _written(
    entry: InboxEntry, reader: InputReader, body: Callable[[InputReader], JsonObject]
) -> SaidInput:
    nobody = InputReader()
    return SaidInput(
        entry.name,
        body(reader),
        None if reader == nobody else lambda: body(nobody),
    )


def _message(rows: RowReader, entry: InboxEntry, _reader: InputReader) -> SaidInput:
    """A Message of a Channel, whether it was posted here or received."""

    message = input_message(rows, entry)
    # Its id, its time and what it answers are said beside what it holds.
    return SaidInput(
        MESSAGE_POSTED,
        message.model_dump(
            mode="json", exclude={"message_id", "reply_to", "occurred_at"}
        ),
    )


def _settled_code(rows: RowReader, entry: InboxEntry, reader: InputReader) -> SaidInput:
    """How a CodeRun ended, with the files it read, which its Operations keep."""

    settlement = settlement_of(rows, entry.body)
    files = files_settled_by(
        rows.where(OPERATION, "claim", str(settlement.claim.claim_id)),
        entry.message_id,
    )
    said = settlement.model_copy(update=files._asdict()).model_dump(mode="json")
    ended = subscription_ended_by(rows, settlement.claim.code_run_id)
    if ended is None:
        return SaidInput(entry.name, said)
    return _written(
        entry,
        reader,
        lambda reads: {**said, **_named(rows, ended, reads), **_ended(True)},
    )


def _firing(rows: RowReader, entry: InboxEntry, reader: InputReader) -> SaidInput:
    """A firing that wakes the model, with what occurred."""

    fired = EventFired.model_validate(entry.body)
    occurrence = readable_occurrence(rows, entry.message_id)
    return _written(
        entry,
        reader,
        lambda reads: {
            **_named(rows, fired.subscription_id, reads),
            **(
                {"unreadable": str(occurrence)}
                if isinstance(occurrence, StoredRowInvalid)
                else {"event": _firing_facts(occurrence.source, reads)}
            ),
            **_ended(fired.last_firing),
        },
    )


def _firing_facts(source: EventSourceValue, reader: InputReader) -> JsonObject:
    """What occurred, without the internal name of the time a timer waited for."""

    facts = event_firing_facts(source)
    facts.pop("schedule_id", None)
    for name in ("fired_at", "occurred_at"):
        if isinstance(at := facts.get(name), int | float):
            facts[name] = _instant(at, reader)
    return facts


def _missed_timer(rows: RowReader, entry: InboxEntry, reader: InputReader) -> SaidInput:
    """Firings of a timer whose time passed, and when it fires next, if it does."""

    missed = EventTimerMissed.model_validate(entry.body)
    return _written(
        entry,
        reader,
        lambda reads: {
            **_named(rows, missed.subscription_id, reads),
            "missed_firings": missed.missed_count,
            "first_missed_at": _instant(missed.first_missed_at, reads),
            "last_missed_at": _instant(missed.last_missed_at, reads),
            **(
                _ended(True)
                if missed.next_due_at is None
                else {"next_fire_at": _instant(missed.next_due_at, reads)}
            ),
        },
    )


def subscription_end(
    rows: RowReader, code_run_id: CodeRunId, reader: InputReader
) -> JsonObject:
    """What the end of a CodeRun says when it was of its subscription's last firing."""

    ended = subscription_ended_by(rows, code_run_id)
    return {} if ended is None else {**_named(rows, ended, reader), **_ended(True)}


def _named(
    rows: RowReader, subscription_id: SubscriptionId, reader: InputReader
) -> JsonObject:
    """The id of a subscription, with the name of its Handle when one is held."""

    said: JsonObject = {"subscription_id": str(subscription_id)}
    handles = reader.handles
    if handles is None:
        view = latest(rows, NAMESPACE_VIEW)
        handles = () if view is None else view.observed().handles
    for handle in handles:
        if handle.state.identity.get("subscription_id") == str(subscription_id):
            said["subscription"] = handle.public_path
            break
    return said


def _instant(at: float, reader: InputReader) -> str:
    return render_iso_timestamp(float(at), timezone_name=reader.timezone_name)


def _ended(ended: bool) -> JsonObject:
    """What an input says when its subscription never fires again."""

    return {"subscription_ended": True} if ended else {}


def _call_end(rows: RowReader, entry: InboxEntry, _reader: InputReader) -> SaidInput:
    """How a call ended. An end that a released build recorded says it itself."""

    if entry.schema_version != context_message_version(entry.name):
        return SaidInput(entry.name, entry.body)
    ended = SyscallEnded.model_validate(entry.body)
    operation = rows.get(OPERATION, str(ended.operation_id))
    if operation is None or operation.outcome is None:
        raise LookupError(
            "An input names a call that has not ended here; "
            f"message_id={entry.message_id!r} operation_id={ended.operation_id!r}"
        )
    said = operation.model_dump(mode="json", include=set(_SAID_OF_AN_END))
    return SaidInput(
        entry.name,
        {name: said[name] for name in _SAID_OF_AN_END if said.get(name) is not None},
    )


type _Said = Callable[[RowReader, InboxEntry, InputReader], SaidInput]

# How an input that names a row is said. Any other says what its own body holds.
_SAID_BY_ITS_ROW: Mapping[MessageName, _Said] = {
    MESSAGE_POSTED: _message,
    CONTEXT_MESSAGE_RECEIVED: _message,
    CODE_RUN_SETTLED: _settled_code,
    EVENT_FIRED: _firing,
    EVENT_TIMER_MISSED: _missed_timer,
    **dict.fromkeys(CALL_END_MESSAGE_NAMES, _call_end),
}


def inference_reply_input(
    rows: RowReader, input_message_id: MessageId
) -> PostedCommunicationMessage | None:
    """The person's or the parent's text, when that is what an input is."""

    original = rows.get(MESSAGE, str(input_message_id))
    if original is None or not isinstance(original.content, TextMessageContent):
        return None
    context = context_of(rows)
    own = context.context_id
    if original.channel_id == operator_channel_id(
        own
    ) and original.sender_endpoint_id == dashboard_endpoint_id(own):
        return original
    parent = context.parent_context_id
    if (
        context.layer is AgentRole.WORKSPACE
        and parent is not None
        and original.channel_id == parent_context_channel_id(own, parent)
        and original.sender_endpoint_id == context_endpoint_id(parent)
    ):
        return original
    return None


__all__ = [
    "InputReader",
    "SaidInput",
    "inference_reply_input",
    "subscription_end",
    "what_input_says",
]
