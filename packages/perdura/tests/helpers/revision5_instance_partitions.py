"""Lay an Instance store's current records out in the partitions revision 5 kept.

Revision 6 keeps one partition per Instance object, each kind of record under a
key that starts with its kind. A test that writes a store with the running
build and then rewrites it as an earlier release left it moves every kind back
to the partition it had, under its key without the kind, and reseals the root
over those partitions.
"""

from __future__ import annotations

import sqlite3

from perdura.infra.persistence.message_log.released_upgrade.instance_merge import (
    RETIRED_INSTANCE_PARTITIONS,
)
from perdura.kernel.actor.instance_state_contracts import INSTANCE_OBJECT_PARTITIONS
from perdura.kernel.messaging.actor_current_state import digest_partition_rows

_SPLITTING = "splitting:"


def split_instance_objects(connection: sqlite3.Connection) -> None:
    """Move every kind of Instance record back under its revision 5 partition."""

    for declaration in INSTANCE_OBJECT_PARTITIONS:
        name = declaration.partition.value
        staged = _SPLITTING + name
        connection.execute(
            "INSERT INTO actor_state_partition "
            "(partition, record_count, last_changed_position) "
            "SELECT ?, record_count, last_changed_position FROM actor_state_partition "
            "WHERE partition = ?",
            (staged, name),
        )
        connection.execute(
            "UPDATE actor_state_record SET partition = ? WHERE partition = ?",
            (staged, name),
        )
        connection.execute(
            "DELETE FROM actor_state_partition WHERE partition = ?", (name,)
        )
    for declaration in INSTANCE_OBJECT_PARTITIONS:
        staged = _SPLITTING + declaration.partition.value
        rows = connection.execute(
            "SELECT record_key, last_changed_position FROM actor_state_record "
            "WHERE partition = ? ORDER BY ordinal",
            (staged,),
        ).fetchall()
        for kind in declaration.kinds:
            retired = RETIRED_INSTANCE_PARTITIONS[
                (declaration.partition.value, kind.kind)
            ]
            owned = [
                (str(key), int(changed)) for key, changed in rows if kind.owns_key(key)
            ]
            connection.execute(
                "INSERT INTO actor_state_partition "
                "(partition, record_count, last_changed_position) VALUES (?, ?, ?)",
                (retired, len(owned), max((c for _, c in owned), default=0)),
            )
            connection.executemany(
                "UPDATE actor_state_record SET partition = ?, record_key = ?, "
                "ordinal = ? WHERE partition = ? AND record_key = ?",
                [
                    (retired, key.split("\0", 1)[1], ordinal, staged, key)
                    for ordinal, (key, _) in enumerate(owned)
                ],
            )
        connection.execute(
            "DELETE FROM actor_state_partition WHERE partition = ?", (staged,)
        )
    rows = tuple(
        (str(name), int(count), int(changed))
        for name, count, changed in connection.execute(
            "SELECT partition, record_count, last_changed_position "
            "FROM actor_state_partition ORDER BY partition"
        )
    )
    connection.execute(
        "UPDATE actor_state_root SET root_sha256 = ? WHERE singleton = 1",
        (str(digest_partition_rows(rows)),),
    )


__all__ = ["split_instance_objects"]
