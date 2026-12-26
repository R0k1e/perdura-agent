"""Receive a copy of a message that another Context's store holds.

The copy brings what it needs to be read here: its Channel, the members of it
and their endpoints. It is an input under the fact that received it, and names
the Context and the id it was sent from, so the same message arrives once.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    ChannelProjection,
    EndpointProjection,
)
from perdura.kernel.communication.channel_rows import is_member
from perdura.kernel.communication.message_rows import record_arrival
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.context.received_message import (
    CONTEXT_MESSAGE_RECEIVED,
    RECEIVE_CONTEXT_MESSAGE,
    ContextMessageReceived,
    ReceiveContextMessage,
)
from perdura.kernel.context.rows import (
    CHANNEL,
    ENDPOINT,
    INPUT,
    MESSAGE,
    ContextTransaction,
)
from perdura.kernel.inbox.claims import receive_input
from perdura.kernel.inbox.request_source import RequestSource, RequestSourceKind
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import CommandName


def receive_message(tx: ContextTransaction, data: ReceiveContextMessage) -> None:
    """Keep a copy of the message as this Context's own input."""

    context, message = tx.context, data.message
    if (
        data.context_id != context.context_id
        or context.lifecycle is not ContextLifecycle.OPEN
    ):
        raise ValueError("Message receiver requires its open owning Context")
    if data.source_context_id == context.context_id:
        raise ValueError("A local Message is already in its canonical owner's store")
    if (
        message.channel_id != data.channel.channel_id
        or context_endpoint_id(context.context_id) not in data.members
    ):
        raise ValueError(
            "Received input requires the receiver's canonical Channel membership"
        )
    if tx.get(MESSAGE, str(message.message_id)) is not None or any(
        entry.source_context_id == data.source_context_id
        for entry in tx.where(INPUT, "source", str(message.message_id))
    ):
        raise ValueError("Canonical source Message was already received")
    _join_channel(tx, data)
    tx.put(message)
    position = tx.fact(
        data.message_id,
        CONTEXT_MESSAGE_RECEIVED,
        ContextMessageReceived(
            context_id=data.context_id,
            source_context_id=data.source_context_id,
            source_message_id=message.message_id,
            channel_id=message.channel_id,
            routing=data.routing,
        ),
        at=data.occurred_at,
        source=data.source,
    )
    if message.sender_endpoint_id != context_endpoint_id(context.context_id):
        receive_input(
            tx,
            tx.facts[-1],
            position=position,
            schema_version=context_message_version(CONTEXT_MESSAGE_RECEIVED),
            goes_on_from=RequestSource(
                kind=RequestSourceKind.MESSAGE, key=str(message.message_id)
            ),
            channel_id=message.channel_id,
            sent_from=(data.source_context_id, message.message_id),
        )
    record_arrival(tx, message)


def _join_channel(tx: ContextTransaction, data: ReceiveContextMessage) -> None:
    """Add what the copy needs of its Channel and this Context does not hold."""

    channel_id, at = data.channel.channel_id, data.message.occurred_at
    for endpoint in data.endpoints:
        if tx.get(ENDPOINT, str(endpoint.endpoint_id)) is None:
            tx.put(EndpointProjection(endpoint=endpoint, registered_at=at))
    if tx.get(CHANNEL, str(channel_id)) is None:
        tx.put(ChannelProjection(definition=data.channel, created_at=at))
    for member in data.members:
        if not is_member(tx, channel_id, member):
            tx.put(ChannelMembership(channel_id=channel_id, endpoint_id=member))


RECEIVED_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    RECEIVE_CONTEXT_MESSAGE: row_command(ReceiveContextMessage, receive_message),
}


__all__ = ["RECEIVED_COMMANDS"]
