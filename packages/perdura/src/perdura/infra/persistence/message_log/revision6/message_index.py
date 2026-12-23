"""Rest a Context's Message records as text and index them by Channel."""

from __future__ import annotations

import sqlite3

from ..held_messages import (
    MESSAGE_CHANNEL_INDEX,
    MESSAGE_CHANNEL_INDEX_SQL,
    MESSAGE_PARTITION,
)
from ..record_payload import unpack_record_payload

_PARTITION = MESSAGE_PARTITION.value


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


__all__ = ["index_context_messages"]
