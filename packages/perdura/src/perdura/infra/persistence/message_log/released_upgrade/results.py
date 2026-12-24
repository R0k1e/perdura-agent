"""Move result versions and publications under their WorkItems.

Revision 5 kept every result version and publication of a Context in one
record. The current revision keeps each in its own: those of a WorkItem in the work
partition under its id, the goal results recorded without one in the legacy
partition. Each carries its place in the one sequence the record held.
"""

from __future__ import annotations

import sqlite3

from perdura.kernel.context.partitions.legacy_execution import (
    CONTEXT_GOAL_RESULT_PUBLICATION,
    CONTEXT_GOAL_RESULT_VERSION,
)
from perdura.kernel.context.partitions.results import publication_key, version_key
from perdura.kernel.context.partitions.work import (
    CONTEXT_RESULT_PUBLICATION,
    CONTEXT_RESULT_VERSION,
)
from perdura.kernel.context.work.publications import (
    ResultStore,
    StoredResultPublication,
    StoredResultVersion,
)

from ..record_payload import unpack_record_payload
from ..retired_partitions import RetiredPartition
from .retired import drop_retired, write_retired


def move_results(connection: sqlite3.Connection) -> None:
    root = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    row = connection.execute(
        "SELECT payload_json, last_changed_position FROM actor_state_record "
        "WHERE partition = ?",
        (RetiredPartition.RESULT_STORE.value,),
    ).fetchone()
    if row is None:
        drop_retired(connection, RetiredPartition.RESULT_STORE.value)
        return
    store = ResultStore.model_validate_json(unpack_record_payload(row[0]))
    changed = int(row[1])
    versions = [
        StoredResultVersion(seq=seq, version=version)
        for seq, version in enumerate(store.versions)
    ]
    publications = [
        StoredResultPublication(seq=seq, publication=publication)
        for seq, publication in enumerate(store.completions)
    ]
    write_retired(
        connection,
        CONTEXT_RESULT_VERSION,
        [
            (str(version_key(item)), item, changed)
            for item in versions
            if item.version.work_item_id is not None
        ],
    )
    write_retired(
        connection,
        CONTEXT_RESULT_PUBLICATION,
        [
            (str(publication_key(item)), item, changed)
            for item in publications
            if item.publication.work_item_id is not None
        ],
    )
    write_retired(
        connection,
        CONTEXT_GOAL_RESULT_VERSION,
        [
            (str(version_key(item)), item, changed)
            for item in versions
            if item.version.work_item_id is None
        ],
    )
    write_retired(
        connection,
        CONTEXT_GOAL_RESULT_PUBLICATION,
        [
            (str(publication_key(item)), item, changed)
            for item in publications
            if item.publication.work_item_id is None
        ],
    )
    drop_retired(connection, RetiredPartition.RESULT_STORE.value)


__all__ = ["move_results"]
