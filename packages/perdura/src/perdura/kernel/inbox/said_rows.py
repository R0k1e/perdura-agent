"""What an input says to the model, read from a Context's rows."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import NamedTuple

from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CODE_RUN_SETTLED
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.events.projections import readable_occurrence
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.rows import (
    MESSAGE,
    OPERATION,
    context_of,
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


def what_input_says(rows: RowReader, entry: InboxEntry) -> SaidInput:
    """What an input says: what it names is read from its row."""

    by_row = _SAID_BY_ITS_ROW.get(entry.name)
    if by_row is None:
        return SaidInput(entry.name, entry.body)
    return by_row(rows, entry)


def _message(rows: RowReader, entry: InboxEntry) -> SaidInput:
    """A Message of a Channel, whether it was posted here or received."""

    message = input_message(rows, entry)
    # Its id, its time and what it answers are said beside what it holds.
    return SaidInput(
        MESSAGE_POSTED,
        message.model_dump(
            mode="json", exclude={"message_id", "reply_to", "occurred_at"}
        ),
    )


def _settled_code(rows: RowReader, entry: InboxEntry) -> SaidInput:
    """How a CodeRun ended, with the files it read, which its Operations keep."""

    settlement = settlement_of(rows, entry.body)
    files = files_settled_by(
        rows.where(OPERATION, "claim", str(settlement.claim.claim_id)),
        entry.message_id,
    )
    return SaidInput(
        entry.name,
        settlement.model_copy(update=files._asdict()).model_dump(mode="json"),
    )


def _firing(rows: RowReader, entry: InboxEntry) -> SaidInput:
    """A firing that wakes the model, with what occurred."""

    fired = EventFired.model_validate(entry.body)
    occurrence = readable_occurrence(rows, entry.message_id)
    if isinstance(occurrence, StoredRowInvalid):
        return SaidInput(
            entry.name,
            {
                "subscription_id": str(fired.subscription_id),
                "unreadable": str(occurrence),
            },
        )
    return SaidInput(
        entry.name,
        {
            "subscription_id": str(fired.subscription_id),
            "source": occurrence.source.model_dump(mode="json"),
            "action": None,
            **fired.model_dump(mode="json", exclude={"subscription_id", "runs_code"}),
        },
    )


def _call_end(rows: RowReader, entry: InboxEntry) -> SaidInput:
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


# How an input that names a row is said. Any other says what its own body holds.
_SAID_BY_ITS_ROW: Mapping[MessageName, Callable[[RowReader, InboxEntry], SaidInput]] = {
    MESSAGE_POSTED: _message,
    CONTEXT_MESSAGE_RECEIVED: _message,
    CODE_RUN_SETTLED: _settled_code,
    EVENT_FIRED: _firing,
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


__all__ = ["SaidInput", "inference_reply_input", "what_input_says"]
