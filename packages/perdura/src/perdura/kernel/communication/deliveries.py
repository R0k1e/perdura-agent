"""What the Agent of a Context sent the person, and what of it is unread."""

from __future__ import annotations

from typing import NamedTuple

from perdura.kernel.communication.channel_reads import read_through, shown_channels
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    MediaMessageContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.pending_requests import dashboard_endpoints
from perdura.kernel.context.rows import ENDPOINT, MESSAGE, context_of
from perdura.kernel.messaging.rows import RowPage, RowReader, row_key
from perdura.primitive.identities import ChannelId, MessageId, OccurredAt

# A Context's deliveries are its newest Messages only; one that holds more
# states so, and the reader is told the answer is not complete.
DELIVERY_ENTRY_BOUND = 500


class DeliveredMessage(NamedTuple):
    """One Message an Agent sent the reader, and whether the reader has read it."""

    message_id: MessageId
    channel_id: ChannelId
    occurred_at: OccurredAt
    unread: bool


class DeliveredMessages(NamedTuple):
    """One Context's deliveries to the person, each group oldest first.

    `unread` and `read` are disjoint and sorted by `(occurred_at, message_id)`,
    so a reader pages and bounds them by time without walking them. `truncated`
    is set when older Messages were left unexamined.
    """

    unread: tuple[DeliveredMessage, ...]
    read: tuple[DeliveredMessage, ...]
    truncated: bool


def delivered_messages(rows: RowReader) -> DeliveredMessages:
    """The newest texts and media the Context's own Agent sent the person.

    What another Agent wrote into the conversation, such as the parent's
    instruction that opened a workspace, is addressed to this Agent.
    """

    readers = dashboard_endpoints(rows)
    channels = shown_channels(rows)
    through = {channel: read_through(rows, channel, readers) for channel in channels}
    sent = sorted(
        (
            numbered
            for sender in _own_agents(rows)
            for channel in channels
            for numbered in _newest_sent(rows, row_key(channel, sender))
        ),
        key=lambda numbered: numbered[0],
        reverse=True,
    )
    entries = sorted(
        (
            DeliveredMessage(
                message.message_id,
                message.channel_id,
                message.occurred_at,
                number > (through[message.channel_id] or 0),
            )
            for number, message in sent[:DELIVERY_ENTRY_BOUND]
        ),
        key=lambda entry: (entry.occurred_at, str(entry.message_id)),
    )
    return DeliveredMessages(
        unread=tuple(entry for entry in entries if entry.unread),
        read=tuple(entry for entry in entries if not entry.unread),
        truncated=len(sent) > DELIVERY_ENTRY_BOUND,
    )


def _own_agents(rows: RowReader) -> tuple[str, ...]:
    owner = context_of(rows).context_id
    return tuple(
        str(row.endpoint.endpoint_id)
        for row in rows.all(ENDPOINT)
        if isinstance(row.endpoint.descriptor, ContextEndpointDescriptor)
        and row.endpoint.descriptor.context_id == owner
    )


def _newest_sent(
    rows: RowReader, sender: str
) -> list[tuple[int, PostedCommunicationMessage]]:
    found: list[tuple[int, PostedCommunicationMessage]] = []
    before: int | None = None
    while len(found) <= DELIVERY_ENTRY_BOUND:
        page = rows.page(
            MESSAGE,
            RowPage(
                lookup=("sender", sender),
                before=before,
                limit=DELIVERY_ENTRY_BOUND + 1,
                newest_first=True,
            ),
        )
        found.extend(
            (number, message)
            for number, message in page
            if isinstance(message.content, TextMessageContent | MediaMessageContent)
        )
        if len(page) <= DELIVERY_ENTRY_BOUND:
            break
        before = page[-1][0]
    return found


__all__ = [
    "DELIVERY_ENTRY_BOUND",
    "DeliveredMessage",
    "DeliveredMessages",
    "delivered_messages",
]
