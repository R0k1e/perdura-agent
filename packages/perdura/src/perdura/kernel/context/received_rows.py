"""Receive a copy of a message that another Context's store holds.

The copy brings what it needs to be read here: its Channel, the members of it
and their endpoints. It is an input under the fact that received it, and names
the Context and the id it was sent from, so the same message arrives once.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    ChannelProjection,
    EndpointProjection,
)
from perdura.kernel.communication.channel_rows import is_member
from perdura.kernel.communication.message_rows import record_arrival
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.context.received_message import (
    CONTEXT_MESSAGE_RECEIVED,
    RECEIVE_CONTEXT_MESSAGE,
    ContextMessageReceived,
    ReceiveContextMessage,
)
from perdura.kernel.context.routing import DeliveryBasis
from perdura.kernel.context.rows import (
    CHANNEL,
    ENDPOINT,
    INPUT,
    MESSAGE,
    ContextTransaction,
)
from perdura.kernel.inbox.claims import receive_input
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import CommandName


def receive_message(tx: ContextTransaction, data: ReceiveContextMessage) -> None:
    """Keep a copy of the message as this Context's own input."""

    context, received = tx.context, data.payload
    if (
        received.context_id != context.context_id
        or context.lifecycle is not ContextLifecycle.OPEN
    ):
        raise ValueError("Message receiver requires its open owning Context")
    if received.source_context_id == context.context_id:
        raise ValueError("A local Message is already in its canonical owner's store")
    frame = received.source_frame
    if (
        frame.message_id != received.source_message_id
        or frame.meta.name != MESSAGE_POSTED
    ):
        raise ValueError("Received input requires its exact canonical source Message")
    payload = MessagePosted.model_validate(frame.payload)
    # A routed copy answers the receiver's own message, in the receiver's own
    # Channel.
    routed = (
        received.routing
        if received.routing is not None
        and received.routing.basis is DeliveryBasis.REPLY_CHAIN
        else None
    )
    if (
        routed is None and payload.channel_id != received.channel.channel_id
    ) or context_endpoint_id(context.context_id) not in received.members:
        raise ValueError(
            "Received input requires the receiver's canonical Channel membership"
        )
    if tx.get(MESSAGE, str(received.source_message_id)) is not None or any(
        entry.source_context_id == received.source_context_id
        for entry in tx.where(INPUT, "source", str(received.source_message_id))
    ):
        raise ValueError("Canonical source Message was already received")
    _join_channel(tx, received)
    posted = PostedCommunicationMessage(
        message_id=received.source_message_id,
        channel_id=received.channel.channel_id,
        sender_endpoint_id=payload.sender_endpoint_id,
        content=payload.content,
        attachments=received.attachments,
        reply_to=frame.meta.reply_to if routed is None else routed.reply_to,
        occurred_at=frame.meta.at,
        origin=payload.origin,
        addressing=payload.addressing,
        alert=payload.alert,
        code_run_id=payload.code_run_id,
        request_flags=payload.request_flags
        if received.request_flags is None
        else received.request_flags,
    )
    tx.put(posted)
    position = tx.fact(
        data.message_id,
        CONTEXT_MESSAGE_RECEIVED,
        received,
        at=data.occurred_at,
        source=data.source,
    )
    receive_input(
        tx,
        tx.facts[-1],
        position=position,
        schema_version=context_message_version(CONTEXT_MESSAGE_RECEIVED),
        channel_id=posted.channel_id,
        sent_from=(received.source_context_id, received.source_message_id),
    )
    record_arrival(tx, posted)


def _join_channel(tx: ContextTransaction, received: ContextMessageReceived) -> None:
    """Add what the copy needs of its Channel and this Context does not hold."""

    channel_id, at = received.channel.channel_id, received.source_frame.meta.at
    for endpoint in received.endpoints:
        if tx.get(ENDPOINT, str(endpoint.endpoint_id)) is None:
            tx.put(EndpointProjection(endpoint=endpoint, registered_at=at))
    if tx.get(CHANNEL, str(channel_id)) is None:
        tx.put(ChannelProjection(definition=received.channel, created_at=at))
    for member in received.members:
        if not is_member(tx, channel_id, member):
            tx.put(ChannelMembership(channel_id=channel_id, endpoint_id=member))


RECEIVED_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    RECEIVE_CONTEXT_MESSAGE: row_command(ReceiveContextMessage, receive_message),
}


__all__ = ["RECEIVED_COMMANDS"]
