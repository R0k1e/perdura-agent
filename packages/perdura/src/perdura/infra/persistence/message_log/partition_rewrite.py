"""Seal the root of a released store after an upgrade changed its records."""

from __future__ import annotations

import sqlite3

from perdura.kernel.messaging.actor_current_state import digest_partition_rows


def reseal_partition_root(connection: sqlite3.Connection) -> None:
    """Recompute the current-state root digest from its partition descriptors.

    The descriptors are read by their stored names: an upgrade step reseals a
    store whose partitions the current catalog does not name.
    """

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


__all__ = ["reseal_partition_root"]
