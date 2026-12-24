"""Index a Context's Message records and rest them packed, in the upgrade of a released store."""

from __future__ import annotations

import sqlite3

from perdura.kernel.context.partitions.message import CONTEXT_COMMUNICATION_MESSAGE

from ..message_index import rebuild_message_index_on
from ..record_payload import pack_record_payload, unpack_record_payload

# The Message records keep this name until the object merge renames them,
# keeping their keys and ordinals, so the index stays valid across it.
_STORED_UNDER = str(CONTEXT_COMMUNICATION_MESSAGE.retired_partition)
# The expression index earlier revision 6 builds kept on the Message bodies.
_RETIRED_CHANNEL_INDEX = "idx_actor_state_message_channel"


def index_context_messages(connection: sqlite3.Connection) -> None:
    """Build `message_index` and pack Message records, on an upgrade copy.

    The index is written from the records, answered requests included; each
    record is stored as the packing rule of every other partition decides.
    """

    root = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    connection.execute(f"DROP INDEX IF EXISTS {_RETIRED_CHANNEL_INDEX}")
    rows = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record WHERE partition = ?",
        (_STORED_UNDER,),
    ).fetchall()
    repacked = [
        (packed, _STORED_UNDER, key)
        for key, payload in rows
        if (packed := pack_record_payload(unpack_record_payload(payload))) != payload
    ]
    connection.executemany(
        "UPDATE actor_state_record SET payload_json = ? "
        "WHERE partition = ? AND record_key = ?",
        repacked,
    )
    rebuild_message_index_on(connection, _STORED_UNDER)


__all__ = ["index_context_messages"]
