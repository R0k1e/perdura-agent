"""The reads that select the Messages a Context opens with, and what one Message holds with it.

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
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.held_messages import held_with
from perdura.kernel.context.partitions.message import CONTEXT_COMMUNICATION_MESSAGE
from perdura.kernel.messaging.actor_current_state import (
    ActorStateStoredRecord,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    MessageId,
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
    "SELECT ordinal, message_id FROM message_index"
    " WHERE kind = 'interaction_request' AND answered_by_ordinal IS NULL"
    " AND channel IN "
)
# A batch of identities one statement reads.
_BATCH = 400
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
                "read_held_message: store is not this Context's; "
                f"path={path} owner_id={owner_id!r}"
            )
        return read(connection)
    finally:
        connection.close()


__all__ = [
    "MESSAGE_PARTITION",
    "StoreMessageCatalog",
    "read_held_message",
]
