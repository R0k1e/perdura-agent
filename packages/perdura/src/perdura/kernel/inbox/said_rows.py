"""What an input says to the model, read from a Context's rows."""

from __future__ import annotations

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
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.rows import MESSAGE, context_of
from perdura.kernel.inbox.claims import input_message
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId
from pydantic import JsonValue


class SaidInput(NamedTuple):
    """An input as the model reads it: the kind of Message and what it holds."""

    name: MessageName
    body: JsonValue


def what_input_says(rows: RowReader, entry: InboxEntry) -> SaidInput:
    """What an input says: a Message of a Channel is read from its row."""

    if entry.name not in {MESSAGE_POSTED, CONTEXT_MESSAGE_RECEIVED}:
        return SaidInput(entry.name, entry.body)
    message = input_message(rows, entry)
    # Its id, its time and what it answers are said beside what it holds.
    return SaidInput(
        MESSAGE_POSTED,
        message.model_dump(
            mode="json", exclude={"message_id", "reply_to", "occurred_at"}
        ),
    )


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
