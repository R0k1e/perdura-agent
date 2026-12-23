"""The index and the reads that select the Messages a Context opens with.

A Context's Message records rest as JSON text, never packed, so the store can
index each by its Channel and order (`MESSAGE_CHANNEL_INDEX_SQL`). A current
read then asks the selection of `perdura.kernel.context.held_messages` through
`StoreMessageCatalog` and reads only the bodies it names.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Mapping

from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.current_state_contracts import (
    CONTEXT_COMMUNICATION_MESSAGE,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateStoredRecord,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import ChannelId, EndpointId, MessageId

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
    "index_context_messages",
]
