"""Remove records from one current-state partition inside an upgrade step."""

from __future__ import annotations

import sqlite3
from collections.abc import Collection

from perdura.kernel.messaging.actor_current_state import (
    ActorStatePartitionDescriptor,
    digest_partition_descriptors,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import LogPosition

_UPDATE_BATCH = 10_000


def delete_partition_records(
    connection: sqlite3.Connection, partition: str, released: Collection[str]
) -> None:
    """Delete records by key, keep ordinals gapless and reseal the root.

    The partition's count and last-changed position are rewritten, and the
    root digest is recomputed from the descriptors.
    """

    if not released:
        return
    rows = connection.execute(
        "SELECT record_key FROM actor_state_record WHERE partition = ? "
        "ORDER BY ordinal",
        (partition,),
    ).fetchall()
    released_keys = set(released)
    kept = [key for (key,) in rows if key not in released_keys]
    connection.executemany(
        "DELETE FROM actor_state_record WHERE partition = ? AND record_key = ?",
        ((partition, key) for key in released_keys),
    )
    # Only rows after the first removal move.
    first_moved = next(
        (ordinal for ordinal, (key,) in enumerate(rows) if key in released_keys),
        len(kept),
    )
    moved = [
        (new_ordinal, key)
        for new_ordinal, key in enumerate(kept)
        if new_ordinal >= first_moved
    ]
    for start in range(0, len(moved), _UPDATE_BATCH):
        connection.executemany(
            "UPDATE actor_state_record SET ordinal = ? "
            "WHERE partition = ? AND record_key = ?",
            [
                (ordinal, partition, key)
                for ordinal, key in moved[start : start + _UPDATE_BATCH]
            ],
        )
    position = connection.execute(
        "SELECT position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()[0]
    connection.execute(
        "UPDATE actor_state_partition SET record_count = ?, "
        "last_changed_position = ? WHERE partition = ?",
        (len(kept), position, partition),
    )
    reseal_partition_root(connection)


def reseal_partition_root(connection: sqlite3.Connection) -> None:
    """Recompute the current-state root digest from its partition descriptors."""

    descriptors = tuple(
        ActorStatePartitionDescriptor(
            partition=ActorStatePartition(name),
            record_count=count,
            last_changed_position=LogPosition(changed),
        )
        for name, count, changed in connection.execute(
            "SELECT partition, record_count, last_changed_position "
            "FROM actor_state_partition ORDER BY partition"
        )
    )
    connection.execute(
        "UPDATE actor_state_root SET root_sha256 = ? WHERE singleton = 1",
        (str(digest_partition_descriptors(descriptors)),),
    )


__all__ = ["delete_partition_records", "reseal_partition_root"]
