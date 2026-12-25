"""What an input says to the model, read from a Context's rows."""

from __future__ import annotations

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
from perdura.kernel.context.received_message import (
    CONTEXT_MESSAGE_RECEIVED,
    ContextMessageReceived,
)
from perdura.kernel.context.rows import MESSAGE, context_of
from perdura.kernel.inbox.claims import find_input
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId


def said_input(rows: RowReader, input_message_id: MessageId) -> InboxEntry | None:
    """What an input says: a received message as its sender wrote it."""

    entry = find_input(rows, input_message_id)
    if entry is None or entry.name != CONTEXT_MESSAGE_RECEIVED:
        return entry
    source = ContextMessageReceived.model_validate(entry.body).source_frame
    # Named still by the id it was received under.
    return entry.model_copy(update={"frame": source})


def require_said_input(rows: RowReader, input_message_id: MessageId) -> InboxEntry:
    """What an input the caller knows was received says."""

    entry = said_input(rows, input_message_id)
    if entry is None:
        raise ValueError(f"Inbox input does not exist; message_id={input_message_id!r}")
    return entry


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


__all__ = ["inference_reply_input", "require_said_input", "said_input"]
