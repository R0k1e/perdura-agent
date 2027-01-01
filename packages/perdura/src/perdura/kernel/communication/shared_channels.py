"""What a Context owes other Contexts it shares a Channel with.

A Channel is registered in one store and its Messages are handed to the other
members in the order they were posted. So the newest one a member was handed
ends the search for what it is owed, however long the Channel is.
"""

from __future__ import annotations

from typing import NamedTuple

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.channel_records import ChannelProjection
from perdura.kernel.communication.channel_rows import channel_members
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    MessageAddressing,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.reads import ContextReads, newest_page
from perdura.kernel.context.rows import (
    CHANNEL,
    DELEGATION,
    INPUT,
    MESSAGE,
    WORK_ITEM,
    context_of,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ChannelId, CommandId, ContextId, MessageId

# How many Messages one read of a Channel takes; most answers are in the first.
_READ_AHEAD = 20


class SharedChannel(NamedTuple):
    """A Channel of this Context that other Contexts are members of."""

    channel: ChannelProjection
    members: tuple[CommunicationEndpoint, ...]
    receivers: tuple[ContextId, ...]


def shared_channels(rows: RowReader) -> tuple[SharedChannel, ...]:
    own = context_of(rows).context_id
    found = []
    for channel in rows.all(CHANNEL):
        members = channel_members(rows, channel.definition.channel_id)
        receivers = tuple(
            member.descriptor.context_id
            for member in members
            if isinstance(member.descriptor, ContextEndpointDescriptor)
            and member.descriptor.context_id != own
        )
        if receivers:
            found.append(SharedChannel(channel, members, receivers))
    return tuple(found)


class Unhanded(NamedTuple):
    """Which of another Context's Messages this one has not got."""

    messages: tuple[PostedCommunicationMessage, ...]
    # Whether one it was handed ends the search: they are handed over in order.
    is_all: bool


def not_handed(
    rows: RowReader,
    source_context_id: ContextId,
    newest_first: tuple[PostedCommunicationMessage, ...],
) -> Unhanded:
    """Look back through what a Context posted for what never came here.

    A Message this Context sent there itself says nothing about the earlier
    ones, so the search goes on behind it.
    """

    context = context_of(rows)
    owed: list[PostedCommunicationMessage] = []
    if context.lifecycle is not ContextLifecycle.OPEN:
        return Unhanded((), True)
    for posted in newest_first:
        if posted.addressing is not MessageAddressing.DIRECTED:
            continue
        if not _was_handed(rows, context, source_context_id, posted.message_id):
            owed.append(posted)
        elif posted.sender_endpoint_id != context_endpoint_id(context.context_id):
            return Unhanded(tuple(owed), True)
    return Unhanded(tuple(owed), False)


def _was_handed(
    rows: RowReader,
    context: ContextMetadata,
    source_context_id: ContextId,
    message_id: MessageId,
) -> bool:
    """Whether a Message of another Context's store is known here.

    This one holds a copy under the same id, sent it there itself as a
    delegated task, or showed it in its own conversation as the answer to one.
    """

    shown = delegated_reply_command_id(
        source_context_id, message_id, context.context_id
    )
    return bool(
        rows.get(MESSAGE, str(message_id))
        or rows.count(DELEGATION, "request", str(message_id))
        or rows.get(MESSAGE, str(derive_message_id(shown, 0)))
    )


def is_a_copy(rows: RowReader, message_id: MessageId) -> bool:
    """Whether a Message here was received from another Context's store."""

    # An input that stands for a Message posted here has that Message's id.
    return any(
        key != str(message_id)
        for _number, (key,) in rows.keys(INPUT, "source", str(message_id))
    )


async def owed_messages(
    contexts: ContextReads,
    source_id: ContextId,
    channel_id: ChannelId,
    receiver_id: ContextId,
) -> tuple[PostedCommunicationMessage, ...]:
    """What one Context still has to hand another of a Channel, oldest first."""

    owed: list[PostedCommunicationMessage] = []
    before: int | None = None
    while True:
        page = await contexts.read(
            source_id,
            lambda rows, start=before: newest_page(
                rows,
                MESSAGE,
                limit=_READ_AHEAD,
                before=start,
                lookup=("channel", str(channel_id)),
            ),
        )
        found = await contexts.read(
            receiver_id,
            lambda rows, sent=page.rows: not_handed(rows, source_id, sent),
        )
        owed.extend(found.messages)
        if found.is_all or page.before is None:
            return tuple(reversed(owed))
        before = page.before


class AnsweredRequest(NamedTuple):
    """What a reply hangs under, from the Message it answers back to the first."""

    chain: tuple[MessageId, ...]
    # The delegator's own Message, when the chain ends at a task it gave.
    anchor: MessageId | None = None


def answered_request(
    rows: RowReader, posted: PostedCommunicationMessage, delegator_id: ContextId
) -> AnsweredRequest | None:
    """What an Agent's text for its delegator answers; None for anything else."""

    own = context_of(rows).context_id
    if (
        posted.channel_id != parent_context_channel_id(own, delegator_id)
        or posted.sender_endpoint_id != context_endpoint_id(own)
        or not isinstance(posted.content, TextMessageContent)
    ):
        return None
    chain: list[MessageId] = []
    cursor = posted.reply_to
    while cursor is not None and cursor not in chain:
        chain.append(cursor)
        for item in rows.where(WORK_ITEM, "request", str(cursor)):
            if (
                item.delegation is not None
                and item.delegation.delegator_context_id == delegator_id
            ):
                return AnsweredRequest(tuple(chain), item.delegation.anchor_message_id)
        held = rows.get(MESSAGE, str(cursor))
        cursor = None if held is None else held.reply_to
    return AnsweredRequest(tuple(chain))


def shown_under(rows: RowReader, answered: AnsweredRequest) -> MessageId | None:
    """Where Personal's conversation shows a reply; None when it has no place.

    That is a message the person routed to the Agent, which Personal holds
    under the same id, or the one the delegated task was made for.
    """

    context = context_of(rows)
    if context.layer is not AgentRole.PERSONAL:
        return None
    for message_id in answered.chain:
        held = rows.get(MESSAGE, str(message_id))
        if held and held.channel_id == operator_channel_id(context.context_id):
            return message_id
    anchor = answered.anchor
    return anchor if anchor and rows.get(MESSAGE, str(anchor)) else None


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
    "AnsweredRequest",
    "SharedChannel",
    "answered_request",
    "delegated_reply_command_id",
    "is_a_copy",
    "owed_messages",
    "shared_channels",
    "shown_under",
]
