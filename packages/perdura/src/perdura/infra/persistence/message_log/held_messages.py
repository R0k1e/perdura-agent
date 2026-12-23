"""The index and the reads that select the Messages a Context opens with.

A Context's Message records rest as JSON text, never packed, so the store can
index each by its Channel and order (`MESSAGE_CHANNEL_INDEX_SQL`). A current
read then asks the selection of `perdura.kernel.context.held_messages` through
`StoreMessageCatalog` and reads only the bodies it names.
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
from perdura.kernel.context.current_state_contracts import (
    CONTEXT_COMMUNICATION_MESSAGE,
)
from perdura.kernel.context.held_messages import held_with
from perdura.kernel.messaging.actor_current_state import (
    ActorStateStoredRecord,
    actor_state_record_key,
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

from .record_payload import unpack_record_payload

MESSAGE_PARTITION = ActorStatePartition.CONTEXT_COMMUNICATION_MESSAGE
_PARTITION = MESSAGE_PARTITION.value
# The partition is spelled in the statements so SQLite can use the partial index.
MESSAGE_CHANNEL_INDEX = "idx_actor_state_message_channel"
MESSAGE_CHANNEL_INDEX_SQL = (
    "CREATE INDEX idx_actor_state_message_channel ON actor_state_record "
    "(json_extract(payload_json, '$.channel_id'), ordinal) "
    "WHERE partition = 'context.communication_message'"
)
_RECENT_QUERY = (
    "SELECT ordinal, record_key FROM actor_state_record "
    "WHERE partition = 'context.communication_message' "
    "AND json_extract(payload_json, '$.channel_id') = ? "
    "ORDER BY ordinal DESC LIMIT ?"
)
_UNREAD_QUERY = (
    "SELECT ordinal, record_key FROM actor_state_record "
    "WHERE partition = 'context.communication_message' "
    "AND json_extract(payload_json, '$.channel_id') = ? AND ordinal > ? "
    "AND json_extract(payload_json, '$.sender_endpoint_id') != ? "
    "ORDER BY ordinal"
)
_RESPONSES_QUERY = (
    "SELECT ordinal, record_key FROM actor_state_record "
    "WHERE partition = 'context.communication_message' "
    "AND json_extract(payload_json, '$.channel_id') = ? AND ordinal > ? "
    "AND json_extract(payload_json, '$.reply_to') = ? "
    "AND json_extract(payload_json, '$.content.kind') = ? "
    "ORDER BY ordinal"
)
# Every reply to one Message: a reply is in its parent's Channel, after it.
_REPLIES_QUERY = (
    "SELECT ordinal, record_key FROM actor_state_record "
    "WHERE partition = 'context.communication_message' "
    "AND json_extract(payload_json, '$.channel_id') = ? AND ordinal > ? "
    "AND json_extract(payload_json, '$.reply_to') = ? "
    "ORDER BY ordinal"
)
# A Channel's interaction requests that no later response of it answers; both
# sides read the Channel through its index.
_OPEN_REQUESTS_QUERY = (
    "SELECT ordinal, record_key FROM actor_state_record AS request "
    "WHERE partition = 'context.communication_message' "
    "AND json_extract(payload_json, '$.channel_id') = ? "
    "AND json_extract(payload_json, '$.content.kind') = ? "
    "AND NOT EXISTS (SELECT 1 FROM actor_state_record "
    "WHERE partition = 'context.communication_message' "
    "AND json_extract(payload_json, '$.channel_id') = ? "
    "AND ordinal > request.ordinal "
    "AND json_extract(payload_json, '$.reply_to') = "
    "json_extract(request.payload_json, '$.message_id') "
    "AND json_extract(payload_json, '$.content.kind') = ?) "
    "ORDER BY ordinal"
)
# A Channel's approval cards of one permission goal epoch, answered or not.
_APPROVAL_CARDS_QUERY = (
    "SELECT ordinal, record_key FROM actor_state_record "
    "WHERE partition = 'context.communication_message' "
    "AND json_extract(payload_json, '$.channel_id') = ? "
    "AND json_extract(payload_json, '$.content.kind') = ? "
    "AND json_extract(payload_json, '$.content.request.intent') = ? "
    "AND json_extract(payload_json, '$.content.request.goal_epoch') = ? "
    "ORDER BY ordinal"
)
if f"partition = '{_PARTITION}'" not in MESSAGE_CHANNEL_INDEX_SQL:
    raise RuntimeError("The Message index names another partition")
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
        key = str(actor_state_record_key(str(message_id)))
        row = self._connection.execute(
            "SELECT ordinal FROM actor_state_record "
            "WHERE partition = ? AND record_key = ?",
            (_PARTITION, key),
        ).fetchone()
        if row is None:
            return None
        self._keys[int(row[0])] = key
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
                str(request.channel_id),
                order,
                str(request.message_id),
                MessageContentKind.INTERACTION_RESPONSE.value,
            ),
        )

    def replies(self, message: PostedCommunicationMessage, order: int) -> Iterable[int]:
        return self._orders(
            _REPLIES_QUERY,
            (str(message.channel_id), order, str(message.message_id)),
        )

    def approval_cards(self, channel_id: ChannelId, goal_epoch: int) -> Iterable[int]:
        return self._orders(
            _APPROVAL_CARDS_QUERY,
            (
                str(channel_id),
                MessageContentKind.INTERACTION_REQUEST.value,
                InteractionIntent.APPROVAL.value,
                goal_epoch,
            ),
        )

    def open_requests(self, channel_id: ChannelId) -> Iterable[int]:
        return self._orders(
            _OPEN_REQUESTS_QUERY,
            (
                str(channel_id),
                MessageContentKind.INTERACTION_REQUEST.value,
                str(channel_id),
                MessageContentKind.INTERACTION_RESPONSE.value,
            ),
        )


# Paged reads for query paths: `perdura.kernel.communication.stored_messages`.
# Every statement names the partition and spells the Channel expression as the
# index does, and bounds orders by the state it serves (`ordinal < through`).
_FROM = (
    " FROM actor_state_record WHERE partition = 'context.communication_message'"
    " AND ordinal < ?"
)
_IN_CHANNEL = " AND json_extract(payload_json, '$.channel_id') = ?"
_KIND = "json_extract(payload_json, '$.content.kind')"
_SENDER = "json_extract(payload_json, '$.sender_endpoint_id')"
_REPLY_TO = "json_extract(payload_json, '$.reply_to')"
_BODY = (
    "SELECT partition, record_key, ordinal, payload_json, payload_sha256, "
    "last_changed_position"
)
_REQUEST = MessageContentKind.INTERACTION_REQUEST.value
_RESPONSE = MessageContentKind.INTERACTION_RESPONSE.value
# A host-policy explanation is an approval that waits for nobody.
_WAITS_FOR_A_PERSON = (
    " AND NOT (json_extract(payload_json, '$.content.request.intent') = 'approval'"
    " AND json_extract(payload_json, '$.content.request.waits_for_decision') = 0)"
)
# A batch of identities or bodies one statement reads.
_BATCH = 400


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
            f"{_BODY}{_FROM}{condition}{order}", (self._through, *parameters)
        )
        return tuple(_decoded(tuple(row)) for row in rows)

    def by_id(self, message_ids: Iterable[MessageId]) -> dict[MessageId, StoredMessage]:
        keys = sorted({str(actor_state_record_key(str(item))) for item in message_ids})
        found: dict[MessageId, StoredMessage] = {}
        for batch in _batches(keys):
            for stored in self._messages(
                f" AND record_key IN ({_marks(len(batch))})", tuple(batch)
            ):
                found[stored.message.message_id] = stored
        return found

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
            condition += " AND ordinal < ?"
            parameters.append(before)
        if sender is not None:
            condition += f" AND {_SENDER} = ?"
            parameters.append(str(sender))
        if kind is not None:
            condition += f" AND {_KIND} = ?"
            parameters.append(kind.value)
        parameters.append(limit)
        return self._messages(
            condition, tuple(parameters), " ORDER BY ordinal DESC LIMIT ?"
        )

    def channel_tally(self, channel_id: ChannelId) -> ChannelTally:
        count, first, latest = self._connection.execute(
            f"SELECT COUNT(*), MIN(ordinal), MAX(ordinal){_FROM}{_IN_CHANNEL}",
            (self._through, str(channel_id)),
        ).fetchone()
        newest = (
            None
            if latest is None
            else self._messages(" AND ordinal = ?", (int(latest),))[0]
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
            f"{_IN_CHANNEL} AND ordinal > ? AND {_KIND} != ?"
            f" AND {_SENDER} NOT IN ({_marks(len(senders))})"
        )
        parameters = (str(channel_id), after, _REQUEST, *senders)
        count, first, latest = self._connection.execute(
            f"SELECT COUNT(*), MIN(ordinal), MAX(ordinal){_FROM}{condition}",
            (self._through, *parameters),
        ).fetchone()
        ends = {
            int(order): MessageId(str(identity))
            for order, identity in self._connection.execute(
                "SELECT ordinal, json_extract(payload_json, '$.message_id')"
                f"{_FROM} AND ordinal IN (?, ?)",
                (self._through, first, latest),
            )
        }
        return UnreadTally(
            count=int(count),
            first=None if first is None else ends[int(first)],
            latest=None if latest is None else ends[int(latest)],
            alerts=self._messages(
                f"{condition} AND json_extract(payload_json, '$.alert') = 1",
                parameters,
                " ORDER BY ordinal",
            ),
        )

    def open_requests(self, channel_id: ChannelId) -> tuple[StoredMessage, ...]:
        answered = {
            str(reply_to)
            for (reply_to,) in self._connection.execute(
                f"SELECT {_REPLY_TO}{_FROM}{_IN_CHANNEL} AND {_KIND} = ?",
                (self._through, str(channel_id), _RESPONSE),
            )
        }
        open_keys = [
            str(key)
            for key, identity in self._connection.execute(
                f"SELECT record_key, json_extract(payload_json, '$.message_id')"
                f"{_FROM}{_IN_CHANNEL} AND {_KIND} = ?{_WAITS_FOR_A_PERSON}",
                (self._through, str(channel_id), _REQUEST),
            )
            if str(identity) not in answered
        ]
        found: list[StoredMessage] = []
        for batch in _batches(open_keys):
            found.extend(
                self._messages(
                    f" AND record_key IN ({_marks(len(batch))})", tuple(batch)
                )
            )
        return tuple(sorted(found))

    def requests(self) -> tuple[StoredMessage, ...]:
        return self._messages(f" AND {_KIND} = ?", (_REQUEST,), " ORDER BY ordinal")

    def request_owners(
        self, runs: frozenset[tuple[ContextId, RunId]]
    ) -> tuple[RequestOwner, ...]:
        if not runs:
            return ()
        wanted = {(str(context), str(run)) for context, run in runs}
        return tuple(
            RequestOwner(MessageId(identity), ContextId(context), RunId(run))
            for identity, context, run in self._connection.execute(
                "SELECT json_extract(payload_json, '$.message_id'), "
                "json_extract(payload_json, '$.content.context_id'), "
                "json_extract(payload_json, '$.content.run_id')"
                f"{_FROM} AND {_KIND} = ? "
                "AND json_extract(payload_json, '$.content.run_id') IN "
                f"({_marks(len({run for _, run in wanted}))}) ORDER BY ordinal",
                (self._through, _REQUEST, *sorted({run for _, run in wanted})),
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
                f" AND {_KIND} = ? AND {_REPLY_TO} IN ({_marks(len(batch))})",
                (_RESPONSE, *batch),
                " ORDER BY ordinal",
            ):
                parent = stored.message.reply_to
                if parent is not None:
                    found.setdefault(parent, stored)
        return found

    def reply_edges(self, channel_id: ChannelId) -> tuple[ReplyEdge, ...]:
        return tuple(
            ReplyEdge(int(order), MessageId(identity), MessageId(reply_to))
            for order, identity, reply_to in self._connection.execute(
                "SELECT ordinal, json_extract(payload_json, '$.message_id'), "
                f"{_REPLY_TO}{_FROM}{_IN_CHANNEL} AND {_REPLY_TO} IS NOT NULL "
                "ORDER BY ordinal",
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
            f" AND json_extract(payload_json, '$.channel_id') IN "
            f"({_marks(len(channels))}) AND {_SENDER} IN ({_marks(len(sending))})"
            f" AND {_KIND} IN ({_marks(len(kinds_named))})",
            (*channels, *sending, *kinds_named, limit),
            " ORDER BY ordinal DESC LIMIT ?",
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
            "SELECT json_extract(payload_json, '$.occurred_at'), "
            f"{_KIND}, {_SENDER}, "
            "json_extract(payload_json, '$.content.answered_by_policy')"
            f"{_FROM} AND json_extract(payload_json, '$.channel_id') IN "
            f"({_marks(len(channels))}) ORDER BY ordinal",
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
            f"SELECT 1{_FROM} AND {_KIND} = ? AND {_SENDER} IN "
            f"({_marks(len(sending))}) AND COALESCE("
            "json_extract(payload_json, '$.addressing'), ?) = ? LIMIT 1",
            (
                self._through,
                MessageContentKind.TEXT.value,
                *sending,
                MessageAddressing.DIRECTED.value,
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
        condition = " AND ordinal > ?"
        parameters: list[object] = [after]
        if channel_ids is not None:
            if not channel_ids:
                return ()
            channels = sorted(str(item) for item in channel_ids)
            condition += (
                " AND json_extract(payload_json, '$.channel_id') IN "
                f"({_marks(len(channels))})"
            )
            parameters.extend(channels)
        if with_attachments:
            condition += " AND json_array_length(payload_json, '$.attachments') > 0"
        parameters.append(limit)
        return self._messages(condition, tuple(parameters), " ORDER BY ordinal LIMIT ?")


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


def index_context_messages(connection: sqlite3.Connection) -> None:
    """Rest a Context's Message records as text and index them, on an upgrade copy."""

    root = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    packed = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record "
        "WHERE partition = ? AND typeof(payload_json) = 'blob'",
        (_PARTITION,),
    ).fetchall()
    connection.executemany(
        "UPDATE actor_state_record SET payload_json = ? "
        "WHERE partition = ? AND record_key = ?",
        [(unpack_record_payload(payload), _PARTITION, key) for key, payload in packed],
    )
    if (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
            (MESSAGE_CHANNEL_INDEX,),
        ).fetchone()
        is None
    ):
        connection.execute(MESSAGE_CHANNEL_INDEX_SQL)


__all__ = [
    "MESSAGE_CHANNEL_INDEX",
    "MESSAGE_CHANNEL_INDEX_SQL",
    "MESSAGE_PARTITION",
    "StoreMessageCatalog",
    "StoredMessageQueries",
    "index_context_messages",
    "read_held_message",
    "read_stored_messages",
]
