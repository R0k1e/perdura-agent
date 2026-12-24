"""Close the upgrade of a released store on the upgraded copy."""

from __future__ import annotations

import sqlite3

from perdura.abi.notice.message_definition import MessageScope

from ..format_identity import PERSISTENCE_FORMAT_REVISION
from ..partition_rewrite import reseal_partition_root
from ..schema import stored_scope_on


def seal_released_upgrade(connection: sqlite3.Connection) -> None:
    """Reseal the root over the merged partitions, then compact the copy.

    The merge leaves the pages of every moved and dropped record free; a
    VACUUM returns them, so the upgraded store is no larger than its source.
    """

    if stored_scope_on(connection) is MessageScope.CONTEXT:
        reseal_partition_root(connection)
    connection.execute(f"PRAGMA user_version = {PERSISTENCE_FORMAT_REVISION}")
    connection.commit()
    connection.execute("VACUUM")


__all__ = ["seal_released_upgrade"]
