"""The reads that select the Messages a Context opens with, and its paged reads.

Every Message record has a row in the store's `message_index` table
(`.message_index`). Each question below is an indexed read of that table and a
read of only the bodies it names; no statement reads a Message body, so the
bodies rest packed like every other record. A current read asks the selection
of `perdura.kernel.context.held_messages` through `StoreMessageCatalog`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path

from perdura.abi.plugin.interaction_intent import InteractionIntent
from perdura.kernel.communication.models import (
    MessageAddressing,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.stored_messages import (
    ChannelTally,
    ExchangeTimes,
    ReplyEdge,
    RequestOwner,
    StoredMessage,
    UnreadTally,
)
from perdura.kernel.context.held_messages import held_with
from perdura.kernel.context.partitions.inbox import CONTEXT_INBOX_SETTLED
from perdura.kernel.context.partitions.message import CONTEXT_COMMUNICATION_MESSAGE
from perdura.kernel.inbox.models import InboxEntry, SettledKey
from perdura.kernel.messaging.actor_current_state import (
    ActorStateStoredRecord,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
)

from .message_index import MESSAGE_PARTITION_NAME, channel_number
from .record_payload import unpack_record_payload

MESSAGE_PARTITION = ActorStatePartition.CONTEXT_MESSAGE
_PARTITION = MESSAGE_PARTITION.value
if _PARTITION != MESSAGE_PARTITION_NAME:
    raise RuntimeError("The Message index names another partition")
_RECENT_QUERY = (
    "SELECT ordinal, message_id FROM message_index WHERE channel = (SELECT number FROM message_channel WHERE channel_id = ?) "
    "ORDER BY ordinal DESC LIMIT ?"
)
_UNREAD_QUERY = (
    "SELECT ordinal, message_id FROM message_index "
    "WHERE channel = (SELECT number FROM message_channel WHERE channel_id = ?) AND ordinal > ? AND sender_endpoint_id != ? "
    "ORDER BY ordinal"
)
_RESPONSES_QUERY = (
    "SELECT ordinal, message_id FROM message_index "
    "WHERE reply_to = ? AND ordinal > ? AND channel = (SELECT number FROM message_channel WHERE channel_id = ?) AND kind = ? "
    "ORDER BY ordinal"
)
# Every reply to one Message: a reply is in its parent's Channel, after it.
_REPLIES_QUERY = (
    "SELECT ordinal, message_id FROM message_index "
    "WHERE reply_to = ? AND ordinal > ? AND channel = (SELECT number FROM message_channel WHERE channel_id = ?) ORDER BY ordinal"
)
# The interaction requests of the given Channels that no response answers.
_OPEN_REQUESTS_QUERY = (
    "SELECT ordinal, message_id FROM message_index "
    "WHERE channel = (SELECT number FROM message_channel WHERE channel_id = ?) AND kind = 'interaction_request' "
    "AND answered_by_ordinal IS NULL ORDER BY ordinal"
)
# A Channel's approval cards of one permission goal epoch, answered or not.
_APPROVAL_CARDS_QUERY = (
    "SELECT ordinal, message_id FROM message_index "
    "WHERE channel = (SELECT number FROM message_channel WHERE channel_id = ?) "
    "AND kind = 'interaction_request' AND intent = ? "
    "AND goal_epoch = ? ORDER BY ordinal"
)
_RECORD_QUERY = (
    "SELECT partition, record_key, ordinal, payload_json, payload_sha256, "
    "last_changed_position FROM actor_state_record "
    "WHERE partition = ? AND record_key = ?"
)


class StoreMessageCatalog:
    """The selection's questions, answered on one read snapshot of a store.

    It keeps every record it read, for the materialization it is part of.
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        record_of: Callable[[tuple[object, ...]], ActorStateStoredRecord],
    ) -> None:
        self._connection = connection
        self._record_of = record_of
        self._keys: dict[int, str] = {}
        self.records: dict[int, ActorStateStoredRecord] = {}

    def _orders(self, query: str, parameters: tuple[object, ...]) -> list[int]:
        orders: list[int] = []
        for ordinal, key in self._connection.execute(query, parameters):
            self._keys[int(ordinal)] = str(key)
            orders.append(int(ordinal))
        return orders

    def recent(self, channel_id: ChannelId, limit: int) -> Iterable[int]:
        return self._orders(_RECENT_QUERY, (str(channel_id), limit))

    def unread(
        self, channel_id: ChannelId, order: int, reader: EndpointId
    ) -> Iterable[int]:
        return self._orders(_UNREAD_QUERY, (str(channel_id), order, str(reader)))

    def order_of(self, message_id: MessageId) -> int | None:
        row = self._connection.execute(
            "SELECT ordinal, record_key FROM actor_state_record "
            "WHERE partition = ? AND record_key = ?",
            (_PARTITION, str(message_id)),
        ).fetchone()
        if row is None:
            return None
        self._keys[int(row[0])] = str(row[1])
        return int(row[0])

    def bodies(self, orders: Iterable[int]) -> Mapping[int, PostedCommunicationMessage]:
        read: dict[int, PostedCommunicationMessage] = {}
        for order in orders:
            row = self._connection.execute(
                _RECORD_QUERY, (_PARTITION, self._keys[order])
            ).fetchone()
            if row is None or int(row[2]) != order:
                raise ValueError("A Message record moved during one read snapshot")
            record = self._record_of(tuple(row))
            self.records[order] = record
            read[order] = CONTEXT_COMMUNICATION_MESSAGE.decode_record(record)
        return read

    def responses_to(
        self, request: PostedCommunicationMessage, order: int
    ) -> Iterable[int]:
        return self._orders(
            _RESPONSES_QUERY,
            (
                str(request.message_id),
                order,
                str(request.channel_id),
                MessageContentKind.INTERACTION_RESPONSE.value,
            ),
        )

    def replies(self, message: PostedCommunicationMessage, order: int) -> Iterable[int]:
        return self._orders(
            _REPLIES_QUERY,
            (str(message.message_id), order, str(message.channel_id)),
        )

    def approval_cards(self, channel_id: ChannelId, goal_epoch: int) -> Iterable[int]:
        return self._orders(
            _APPROVAL_CARDS_QUERY,
            (str(channel_id), InteractionIntent.APPROVAL.value, goal_epoch),
        )

    def open_requests(self, channel_ids: Iterable[ChannelId]) -> Iterable[int]:
        wanted = sorted({str(item) for item in channel_ids})
        orders: list[int] = []
        for batch in _batches(wanted):
            orders.extend(
                self._orders(
                    _OPEN_REQUESTS_QUERY + channel_number(len(batch)), tuple(batch)
                )
            )
        return sorted(orders)


# Paged reads for query paths: `perdura.kernel.communication.stored_messages`.
# Every statement selects index rows (`m`) and joins only the bodies it returns
# (`r`), bounded by the state it serves (`m.ordinal < through`).
_FROM = " FROM message_index AS m WHERE m.ordinal < ?"
_JOINED = (
    " FROM message_index AS m JOIN actor_state_record AS r"
    " ON r.partition = 'context.message'"
    " AND r.record_key = m.message_id WHERE m.ordinal < ?"
)
_IN_CHANNEL = (
    " AND m.channel = (SELECT number FROM message_channel WHERE channel_id = ?)"
)
_BODY = (
    "SELECT r.partition, r.record_key, r.ordinal, r.payload_json, "
    "r.payload_sha256, r.last_changed_position"
)
_BY_KEY = (
    " AND m.ordinal IN (SELECT ordinal FROM actor_state_record"
    " WHERE partition = ? AND record_key IN "
)
_SETTLED_INPUTS = (
    "SELECT partition, record_key, ordinal, payload_json, payload_sha256, "
    "last_changed_position FROM actor_state_record "
    "WHERE partition = ? AND record_key IN "
)
_REQUEST = MessageContentKind.INTERACTION_REQUEST.value
_RESPONSE = MessageContentKind.INTERACTION_RESPONSE.value
# A host-policy explanation is an approval that waits for nobody.
_WAITS_FOR_A_PERSON = " AND NOT (m.intent = 'approval' AND m.waits_for_decision = 0)"
# Unanswered as of the state served: no response, or one posted after it.
_UNANSWERED = " AND (m.answered_by_ordinal IS NULL OR m.answered_by_ordinal >= ?)"
# A batch of identities or bodies one statement reads.
_BATCH = 400


_OPEN_REQUESTS_QUERY = (
    "SELECT ordinal, message_id FROM message_index"
    " WHERE kind = 'interaction_request' AND answered_by_ordinal IS NULL"
    " AND channel IN "
)


def _marks(count: int) -> str:
    return ", ".join("?" * count)


def _batches[ItemT](items: Sequence[ItemT]) -> Iterator[Sequence[ItemT]]:
    for start in range(0, len(items), _BATCH):
        yield items[start : start + _BATCH]


def _stored_record(row: tuple[object, ...]) -> ActorStateStoredRecord:
    return ActorStateStoredRecord.model_validate(
        {
            "partition": row[0],
            "record_key": row[1],
            "ordinal": row[2],
            "payload_json": unpack_record_payload(row[3]),
            "payload_sha256": row[4],
            "last_changed_position": row[5],
        }
    )


class StoredMessageQueries:
    """The paged reads of one Context's Messages, on one read snapshot of its store.

    Each read answers for the Messages whose order is below `through`.
    """

    def __init__(self, connection: sqlite3.Connection, through: int) -> None:
        self._connection = connection
        self._through = through

    def _messages(
        self, condition: str, parameters: tuple[object, ...], order: str = ""
    ) -> tuple[StoredMessage, ...]:
        rows = self._connection.execute(
            f"{_BODY}{_JOINED}{condition}{order}", (self._through, *parameters)
        )
        return tuple(_decoded(tuple(row)) for row in rows)

    def by_id(self, message_ids: Iterable[MessageId]) -> dict[MessageId, StoredMessage]:
        wanted = sorted({str(item) for item in message_ids})
        found: dict[MessageId, StoredMessage] = {}
        for batch in _batches(wanted):
            for stored in self._messages(
                _BY_KEY + "(" + _marks(len(batch)) + "))",
                (_PARTITION, *batch),
            ):
                found[stored.message.message_id] = stored
        return found

    def settled_inputs(self, keys: Iterable[SettledKey]) -> tuple[InboxEntry, ...]:
        """The settled Inbox entries these keys name; an absent one is left out."""

        wanted = sorted(
            {str(CONTEXT_INBOX_SETTLED.key(*map(str, key))) for key in keys}
        )
        found: list[InboxEntry] = []
        for batch in _batches(wanted):
            rows = self._connection.execute(
                _SETTLED_INPUTS + "(" + _marks(len(batch)) + ")",
                (CONTEXT_INBOX_SETTLED.partition.value, *batch),
            )
            found.extend(
                CONTEXT_INBOX_SETTLED.decode_record(_stored_record(tuple(row)))
                for row in rows
            )
        return tuple(found)

    def channel_page(
        self,
        channel_id: ChannelId,
        *,
        before: int | None,
        limit: int,
        sender: EndpointId | None,
        kind: MessageContentKind | None,
    ) -> tuple[StoredMessage, ...]:
        condition = _IN_CHANNEL
        parameters: list[object] = [str(channel_id)]
        if before is not None:
            condition += " AND m.ordinal < ?"
            parameters.append(before)
        if sender is not None:
            condition += " AND m.sender_endpoint_id = ?"
            parameters.append(str(sender))
        if kind is not None:
            condition += " AND m.kind = ?"
            parameters.append(kind.value)
        parameters.append(limit)
        return self._messages(
            condition, tuple(parameters), " ORDER BY m.ordinal DESC LIMIT ?"
        )

    def channel_tally(self, channel_id: ChannelId) -> ChannelTally:
        count, first, latest = self._connection.execute(
            f"SELECT COUNT(*), MIN(m.ordinal), MAX(m.ordinal){_FROM}{_IN_CHANNEL}",
            (self._through, str(channel_id)),
        ).fetchone()
        newest = (
            None
            if latest is None
            else self._messages(" AND m.ordinal = ?", (int(latest),))[0]
        )
        return ChannelTally(
            message_count=int(count),
            first_order=None if first is None else int(first),
            latest=newest,
        )

    def unread(
        self, channel_id: ChannelId, *, after: int, readers: frozenset[EndpointId]
    ) -> UnreadTally:
        senders = sorted(str(reader) for reader in readers)
        condition = (
            f"{_IN_CHANNEL} AND m.ordinal > ? AND m.kind != ?"
            f" AND m.sender_endpoint_id NOT IN ({_marks(len(senders))})"
        )
        parameters = (str(channel_id), after, _REQUEST, *senders)
        count, first, latest = self._connection.execute(
            f"SELECT COUNT(*), MIN(m.ordinal), MAX(m.ordinal){_FROM}{condition}",
            (self._through, *parameters),
        ).fetchone()
        ends = {
            int(order): MessageId(str(identity))
            for order, identity in self._connection.execute(
                f"SELECT m.ordinal, m.message_id{_FROM} AND m.ordinal IN (?, ?)",
                (self._through, first, latest),
            )
        }
        return UnreadTally(
            count=int(count),
            first=None if first is None else ends[int(first)],
            latest=None if latest is None else ends[int(latest)],
            alerts=self._messages(
                f"{condition} AND m.alert = 1", parameters, " ORDER BY m.ordinal"
            ),
        )

    def open_requests(self, channel_id: ChannelId) -> tuple[StoredMessage, ...]:
        return self._messages(
            f"{_IN_CHANNEL} AND m.kind = ?{_WAITS_FOR_A_PERSON}{_UNANSWERED}",
            (str(channel_id), _REQUEST, self._through),
            " ORDER BY m.ordinal",
        )

    def requests(self) -> tuple[StoredMessage, ...]:
        return self._messages(" AND m.kind = ?", (_REQUEST,), " ORDER BY m.ordinal")

    def request_owners(
        self, runs: frozenset[tuple[ContextId, RunId]]
    ) -> tuple[RequestOwner, ...]:
        if not runs:
            return ()
        wanted = {(str(context), str(run)) for context, run in runs}
        named = sorted({run for _, run in wanted})
        return tuple(
            RequestOwner(MessageId(identity), ContextId(context), RunId(run))
            for identity, context, run in self._connection.execute(
                "SELECT m.message_id, m.request_context_id, m.request_run_id"
                f"{_FROM} AND m.kind = ? AND m.request_run_id IN "
                f"({_marks(len(named))}) ORDER BY m.ordinal",
                (self._through, _REQUEST, *named),
            )
            if (str(context), str(run)) in wanted
        )

    def responses_to(
        self, request_ids: Iterable[MessageId]
    ) -> dict[MessageId, StoredMessage]:
        wanted = sorted({str(item) for item in request_ids})
        found: dict[MessageId, StoredMessage] = {}
        for batch in _batches(wanted):
            for stored in self._messages(
                f" AND m.kind = ? AND m.reply_to IN ({_marks(len(batch))})",
                (_RESPONSE, *batch),
                " ORDER BY m.ordinal",
            ):
                parent = stored.message.reply_to
                if parent is not None:
                    found.setdefault(parent, stored)
        return found

    def reply_edges(self, channel_id: ChannelId) -> tuple[ReplyEdge, ...]:
        return tuple(
            ReplyEdge(int(order), MessageId(identity), MessageId(reply_to))
            for order, identity, reply_to in self._connection.execute(
                f"SELECT m.ordinal, m.message_id, m.reply_to{_FROM}{_IN_CHANNEL} "
                "AND m.reply_to IS NOT NULL ORDER BY m.ordinal",
                (self._through, str(channel_id)),
            )
        )

    def sent_by(
        self,
        channel_ids: frozenset[ChannelId],
        senders: frozenset[EndpointId],
        *,
        kinds: frozenset[MessageContentKind],
        limit: int,
    ) -> tuple[StoredMessage, ...]:
        if not channel_ids or not senders or not kinds:
            return ()
        channels = sorted(str(item) for item in channel_ids)
        sending = sorted(str(item) for item in senders)
        kinds_named = sorted(kind.value for kind in kinds)
        return self._messages(
            f" AND m.channel IN {channel_number(len(channels))}"
            f" AND m.sender_endpoint_id IN ({_marks(len(sending))})"
            f" AND m.kind IN ({_marks(len(kinds_named))})",
            (*channels, *sending, *kinds_named, limit),
            " ORDER BY m.ordinal DESC LIMIT ?",
        )

    def exchange_times(
        self,
        channel_ids: frozenset[ChannelId],
        *,
        agents: frozenset[EndpointId],
        readers: frozenset[EndpointId],
    ) -> ExchangeTimes:
        if not channel_ids:
            return ExchangeTimes((), ())
        channels = sorted(str(item) for item in channel_ids)
        received: list[OccurredAt] = []
        answered: list[OccurredAt] = []
        for at, kind, sender, by_policy in self._connection.execute(
            "SELECT m.occurred_at, m.kind, m.sender_endpoint_id, "
            f"m.answered_by_policy{_FROM} AND m.channel IN "
            f"{channel_number(len(channels))} ORDER BY m.ordinal",
            (self._through, *channels),
        ):
            if kind in _DELIVERED_KINDS and EndpointId(str(sender)) in agents:
                received.append(OccurredAt(float(at)))
            elif (
                kind == _RESPONSE
                and not by_policy
                and EndpointId(str(sender)) in readers
            ):
                answered.append(OccurredAt(float(at)))
        return ExchangeTimes(tuple(received), tuple(answered))

    def any_directed_text(self, senders: frozenset[EndpointId]) -> bool:
        if not senders:
            return False
        sending = sorted(str(item) for item in senders)
        row = self._connection.execute(
            f"SELECT 1{_FROM} AND m.kind = ? AND m.sender_endpoint_id IN "
            f"({_marks(len(sending))}) AND m.addressing = ? LIMIT 1",
            (
                self._through,
                MessageContentKind.TEXT.value,
                *sending,
                MessageAddressing.DIRECTED.value,
            ),
        ).fetchone()
        return row is not None

    def page(
        self,
        *,
        after: int,
        limit: int,
        channel_ids: frozenset[ChannelId] | None,
        with_attachments: bool,
    ) -> tuple[StoredMessage, ...]:
        condition = " AND m.ordinal > ?"
        parameters: list[object] = [after]
        if channel_ids is not None:
            if not channel_ids:
                return ()
            channels = sorted(str(item) for item in channel_ids)
            condition += f" AND m.channel IN {channel_number(len(channels))}"
            parameters.extend(channels)
        if with_attachments:
            condition += " AND m.has_attachments = 1"
        parameters.append(limit)
        return self._messages(
            condition, tuple(parameters), " ORDER BY m.ordinal LIMIT ?"
        )


_DELIVERED_KINDS = frozenset(
    (MessageContentKind.TEXT.value, MessageContentKind.MEDIA.value)
)


def _decoded(row: tuple[object, ...]) -> StoredMessage:
    record = _stored_record(row)
    return StoredMessage(
        record.ordinal, CONTEXT_COMMUNICATION_MESSAGE.decode_record(record)
    )


def read_stored_messages[ResultT](
    path: Path,
    *,
    owner_id: str,
    through: int,
    read: Callable[[StoredMessageQueries], ResultT],
) -> ResultT:
    """Run one paged read on a read-only snapshot of one Context's store."""

    return _on_snapshot(
        path,
        owner_id=owner_id,
        read=lambda connection: read(StoredMessageQueries(connection, through)),
    )


def read_held_message(
    path: Path, *, owner_id: str, message_id: MessageId
) -> dict[int, PostedCommunicationMessage]:
    """One stored Message and what a current view holds with it, by order.

    Empty when the Context has no such Message (`held_with`).
    """

    def read(connection: sqlite3.Connection) -> dict[int, PostedCommunicationMessage]:
        catalog = StoreMessageCatalog(connection, _stored_record)
        order = catalog.order_of(message_id)
        return {} if order is None else held_with((order,), catalog)

    return _on_snapshot(path, owner_id=owner_id, read=read)


def _on_snapshot[ResultT](
    path: Path,
    *,
    owner_id: str,
    read: Callable[[sqlite3.Connection], ResultT],
) -> ResultT:
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        connection.execute("BEGIN")
        root = connection.execute(
            "SELECT scope, owner_id FROM actor_state_root WHERE singleton = 1"
        ).fetchone()
        if root is None or root[0] != "context" or root[1] != owner_id:
            raise ValueError(
                "read_stored_messages: store is not this Context's; "
                f"path={path} owner_id={owner_id!r}"
            )
        return read(connection)
    finally:
        connection.close()


__all__ = [
    "MESSAGE_PARTITION",
    "StoreMessageCatalog",
    "StoredMessageQueries",
    "read_held_message",
    "read_stored_messages",
]
