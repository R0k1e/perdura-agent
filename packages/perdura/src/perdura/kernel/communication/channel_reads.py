"""What is read of a Channel: its Messages by page, a reply thread, what is unread.

A Channel can hold every Message a Context ever got, so nothing here walks one.
A page reads its own rows, a count reads none, and a thread reads the replies it
shows; the rest of a thread is known by its keys.
"""

from __future__ import annotations

from typing import NamedTuple

from perdura.kernel.communication.channel_rows import message_row
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.pending_requests import dashboard_endpoints
from perdura.kernel.context.rows import MEMBERSHIP, MESSAGE, READ_CURSOR
from perdura.kernel.messaging.rows import RowPage, RowReader, row_key
from perdura.primitive.identities import ChannelId, EndpointId, MessageId


class CommunicationQueryError(ValueError):
    """A query cursor or selected communication identity is invalid."""


# How many rows are looked at a time for the first unread Message.
_UNREAD_PAGE = 20


class ChannelSlice(NamedTuple):
    """Some Messages of a Channel, and whether more follow them."""

    messages: tuple[PostedCommunicationMessage, ...]
    has_more: bool

    @property
    def next_cursor(self) -> MessageId | None:
        return self.messages[-1].message_id if self.has_more else None


class ReplyThread(NamedTuple):
    """The Message that began a thread, and some of its replies, oldest first."""

    root: PostedCommunicationMessage
    replies: ChannelSlice


class Unread(NamedTuple):
    """The Messages a person has not read in one Channel. A card is not one."""

    count: int
    first: MessageId | None


def read_through(
    rows: RowReader, channel_id: ChannelId, readers: frozenset[EndpointId]
) -> int | None:
    """The number of the last Message the person read here, None without a cursor.

    One person can hold several endpoints in a Channel but reads it once.
    """

    return max(
        (
            cursor.through_index
            for reader in readers
            if (cursor := rows.get(READ_CURSOR, str(channel_id), str(reader)))
            is not None
        ),
        default=None,
    )


def shown_channels(rows: RowReader) -> frozenset[ChannelId]:
    """The Channels the Dashboard shows: those the person is in."""

    return frozenset(
        membership.channel_id
        for reader in dashboard_endpoints(rows)
        for membership in rows.where(MEMBERSHIP, "endpoint", str(reader))
    )


def channel_messages(
    rows: RowReader,
    channel_id: ChannelId,
    *,
    limit: int,
    cursor: MessageId | None = None,
    sender: EndpointId | None = None,
    kind: MessageContentKind | None = None,
) -> ChannelSlice:
    """The newest Messages of a Channel older than `cursor`, newest first."""

    _require_positive(channel_id, limit)
    before = None if cursor is None else _number_in(rows, channel_id, cursor)
    lookup = (
        ("channel", str(channel_id))
        if sender is None
        else ("sender", row_key(channel_id, sender))
    )
    found: list[PostedCommunicationMessage] = []
    while len(found) <= limit:
        read = rows.page(
            MESSAGE,
            RowPage(lookup=lookup, before=before, limit=limit + 1, newest_first=True),
        )
        found.extend(
            message
            for _number, message in read
            if kind is None or message.content.kind is kind
        )
        if len(read) <= limit:
            break
        before = read[-1][0]
    return ChannelSlice(tuple(found[:limit]), len(found) > limit)


def thread_root(
    rows: RowReader, message: PostedCommunicationMessage
) -> PostedCommunicationMessage:
    """The Message this one answers in the end, itself when it answers none."""

    while message.reply_to is not None:
        message = message_row(rows, message.reply_to)
    return message


def reply_count(rows: RowReader, root_id: MessageId) -> int:
    """How many Messages answer this one, or an answer to it."""

    return len(_replies_below(rows, root_id))


def reply_thread(
    rows: RowReader,
    channel_id: ChannelId,
    anchor: MessageId,
    *,
    limit: int,
    cursor: MessageId | None = None,
) -> ReplyThread:
    """The thread `anchor` is in, its replies after `cursor`, oldest first."""

    _require_positive(channel_id, limit)
    _number_in(rows, channel_id, anchor)
    root = thread_root(rows, message_row(rows, anchor))
    replies = _replies_below(rows, root.message_id)
    if cursor is not None:
        if cursor not in replies:
            raise CommunicationQueryError(
                "The cursor is outside this reply thread; "
                f"anchor={anchor!r} cursor={cursor!r}"
            )
        replies = replies[replies.index(cursor) + 1 :]
    return ReplyThread(
        root,
        ChannelSlice(
            tuple(message_row(rows, reply) for reply in replies[:limit]),
            len(replies) > limit,
        ),
    )


def unread_messages(
    rows: RowReader,
    channel_id: ChannelId,
    readers: frozenset[EndpointId],
    cards: tuple[tuple[int, PostedCommunicationMessage], ...],
) -> Unread:
    """What came after the person's furthest cursor and is not their own.

    `cards` are the numbered interaction requests of the Context, which wait
    for an answer and not for a reader.
    """

    after = read_through(rows, channel_id, readers)
    count = (
        rows.count(MESSAGE, "channel", str(channel_id), after=after)
        - sum(
            rows.count(MESSAGE, "sender", row_key(channel_id, reader), after=after)
            for reader in readers
        )
        - sum(
            card.channel_id == channel_id
            and card.sender_endpoint_id not in readers
            and (after is None or number > after)
            for number, card in cards
        )
    )
    while count:
        page = rows.page(
            MESSAGE,
            RowPage(
                lookup=("channel", str(channel_id)), after=after, limit=_UNREAD_PAGE
            ),
        )
        for number, message in page:
            after = number
            if message.sender_endpoint_id not in readers and not isinstance(
                message.content, InteractionRequestContent
            ):
                return Unread(count, message.message_id)
    return Unread(0, None)


def last_unread(
    rows: RowReader, channel_id: ChannelId, readers: frozenset[EndpointId]
) -> tuple[int, PostedCommunicationMessage] | None:
    """The newest Message here the person has not read, and its number."""

    after = read_through(rows, channel_id, readers)
    before: int | None = None
    while page := rows.page(
        MESSAGE,
        RowPage(
            lookup=("channel", str(channel_id)),
            after=after,
            before=before,
            limit=_UNREAD_PAGE,
            newest_first=True,
        ),
    ):
        for number, message in page:
            before = number
            if message.sender_endpoint_id not in readers and not isinstance(
                message.content, InteractionRequestContent
            ):
                return number, message
    return None


def unread_alerts(
    rows: RowReader, readers: frozenset[EndpointId]
) -> tuple[PostedCommunicationMessage, ...]:
    """The unread Messages that also notify the person, oldest first.

    One stops being an alert exactly when the person's cursor covers it.
    """

    found = [
        numbered
        for channel_id in shown_channels(rows)
        for numbered in rows.page(
            MESSAGE,
            RowPage(
                lookup=("alert", str(channel_id)),
                after=read_through(rows, channel_id, readers),
            ),
        )
        if numbered[1].sender_endpoint_id not in readers
    ]
    return tuple(message for _, message in sorted(found, key=lambda row: row[0]))


def _replies_below(rows: RowReader, root_id: MessageId) -> tuple[MessageId, ...]:
    """Every direct and indirect reply, in the order they were posted."""

    found: list[tuple[int, MessageId]] = []
    pending = [root_id]
    while pending:
        for number, (reply,) in rows.keys(MESSAGE, "reply_to", str(pending.pop())):
            found.append((number, MessageId(reply)))
            pending.append(MessageId(reply))
    return tuple(reply for _number, reply in sorted(found))


def _number_in(rows: RowReader, channel_id: ChannelId, message_id: MessageId) -> int:
    message = rows.get(MESSAGE, str(message_id))
    number = rows.number(MESSAGE, str(message_id))
    if message is None or number is None:
        raise CommunicationQueryError(
            f"The Message a Channel is read from does not exist; {message_id=!r}"
        )
    if message.channel_id != channel_id:
        raise CommunicationQueryError(
            "The Message a Channel is read from belongs to another Channel; "
            f"{channel_id=!r} {message_id=!r} its_channel_id={message.channel_id!r}"
        )
    return number


def _require_positive(channel_id: ChannelId, limit: int) -> None:
    if limit < 1:
        raise CommunicationQueryError(
            f"A page of a Channel holds at least one Message; {channel_id=!r} {limit=}"
        )


__all__ = [
    "ChannelSlice",
    "CommunicationQueryError",
    "ReplyThread",
    "Unread",
    "channel_messages",
    "last_unread",
    "read_through",
    "reply_count",
    "reply_thread",
    "shown_channels",
    "thread_root",
    "unread_alerts",
    "unread_messages",
]
