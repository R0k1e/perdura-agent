"""An aging Context whose long Message history was maintained, and posts to it."""

from __future__ import annotations

from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.models import (
    MessageContentKind,
    TextMessageContent,
)
from perdura.primitive.identities import MessageId, OccurredAt

from helpers.aging_context import CONTEXT_ID

HISTORY_CHANNEL = operator_channel_id(CONTEXT_ID)
TEXT = "A message of ordinary length about the work at hand. " * 4


def agent_post(message_id: MessageId, at: int) -> PostCommunicationMessage:
    """The Agent's post of one more Message after the history."""

    return PostCommunicationMessage(
        channel_id=HISTORY_CHANNEL,
        sender_endpoint_id=context_endpoint_id(CONTEXT_ID),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text=TEXT),
        attachments=(),
        message_id=message_id,
        occurred_at=OccurredAt(1_000_000 + at),
        reply_to=None,
        origin=None,
    )
