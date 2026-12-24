"""Close the revision 6 step on the upgraded copy."""

from __future__ import annotations

import sqlite3

from ..partition_rewrite import reseal_partition_root


def seal_revision6(connection: sqlite3.Connection) -> None:
    """Reseal the root over the merged partitions, then compact the copy.

    The merge leaves the pages of every moved and dropped record free; a
    VACUUM returns them, so the upgraded store is no larger than its source.
    """

    if connection.execute(
        "SELECT 1 FROM actor_state_root WHERE singleton = 1"
    ).fetchone():
        reseal_partition_root(connection)
    connection.execute("PRAGMA user_version = 6")
    connection.commit()
    connection.execute("VACUUM")


__all__ = ["seal_revision6"]
