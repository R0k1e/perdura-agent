"""Move retired Run and Step records into the legacy execution partition."""

from __future__ import annotations

import sqlite3

from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

from .object_merge import merge_partitions


def move_legacy_execution(connection: sqlite3.Connection) -> None:
    """Merge the Run, Step, prompt, name, lineage and summary partitions."""

    root = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    merge_partitions(connection, (ActorStatePartition.CONTEXT_LEGACY_EXECUTION,))


__all__ = ["move_legacy_execution"]
