"""What a Context owes other Contexts it shares a Channel with.

A Channel is registered in one store and its Messages are handed to the other
members in the order they were posted. So the newest Message says whether a
member is owed anything, however long the Channel is.
"""

from __future__ import annotations

from typing import NamedTuple

from perdura.kernel.communication.channel_rows import channel_members
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    MessageAddressing,
)
from perdura.kernel.context.reads import newest_page
from perdura.kernel.context.rows import (
    CHANNEL,
    DELEGATION,
    MESSAGE,
    context_of,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ChannelId, CommandId, ContextId, MessageId


class SharedMessage(NamedTuple):
    """The newest Message of a Channel that another Context is to hold."""

    receiver_id: ContextId
    message_id: MessageId


def newest_shared_messages(rows: RowReader) -> tuple[SharedMessage, ...]:
    own = context_of(rows).context_id
    return tuple(
        SharedMessage(receiver_id, newest)
        for channel in rows.all(CHANNEL)
        if (
            receivers := [
                member.descriptor.context_id
                for member in channel_members(rows, channel.definition.channel_id)
                if isinstance(member.descriptor, ContextEndpointDescriptor)
                and member.descriptor.context_id != own
            ]
        )
        and (newest := _newest_directed(rows, channel.definition.channel_id))
        for receiver_id in receivers
    )


def _newest_directed(rows: RowReader, channel_id: ChannelId) -> MessageId | None:
    before: int | None = None
    while True:
        page = newest_page(
            rows,
            MESSAGE,
            limit=1,
            before=before,
            lookup=("channel", str(channel_id)),
            keep=lambda posted: posted.addressing is MessageAddressing.DIRECTED,
        )
        if page.rows:
            return page.rows[0].message_id
        if page.before is None:
            return None
        before = page.before


def was_handed(
    rows: RowReader, source_context_id: ContextId, message_id: MessageId
) -> bool:
    """Whether this Context has a Message of another one's store.

    It holds a copy under the same id, sent it there itself as a delegated
    task, or showed it in its own conversation as the answer to one.
    """

    shown = delegated_reply_command_id(
        source_context_id, message_id, context_of(rows).context_id
    )
    return bool(
        rows.get(MESSAGE, str(message_id))
        or rows.where(DELEGATION, "request", str(message_id))
        or rows.get(MESSAGE, str(derive_message_id(shown, 0)))
    )


def delegated_reply_command_id(
    receiver_id: ContextId, message_id: MessageId, delegator_id: ContextId
) -> CommandId:
    """The Command that shows an Agent's reply to a task in its delegator's Channel."""

    return CommandId(
        derive_intent_digest(
            "context.delegated_reply",
            str(receiver_id),
            str(message_id),
            str(delegator_id),
        )
    )


__all__ = [
    "SharedMessage",
    "delegated_reply_command_id",
    "newest_shared_messages",
    "was_handed",
]
