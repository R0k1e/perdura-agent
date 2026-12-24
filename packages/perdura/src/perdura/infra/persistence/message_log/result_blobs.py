"""Read the value index of a Context stored in partitions."""

import sqlite3
from contextlib import closing
from pathlib import Path

from perdura.abi.execution.python_value import PythonValueId
from perdura.abi.plugin.resource import ResourceDigest
from perdura.kernel.context.partitions.value import CONTEXT_VALUE
from perdura.kernel.context.value_index import VALUE_KEY
from perdura.kernel.messaging.actor_current_state import (
    ActorStateRecordKey,
    actor_state_record_key,
    parse_actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

from .schema import readonly_uri

# Partitions whose Operation records keep a referenced result body out of line.
RESULT_BODY_PARTITIONS = frozenset(
    (
        ActorStatePartition.CONTEXT_OPERATION,
        ActorStatePartition.CONTEXT_OPERATION_HISTORY,
    )
)


def read_indexed_value_digest(
    database: Path, python_value_id: PythonValueId
) -> ResourceDigest | None:
    """The digest the value index records for one value identity, if any.

    Only a reference recorded before values carried their digest needs this.
    None when the store or the entry does not exist.
    """

    if not database.is_file():
        return None
    prefix = f"{actor_state_record_key(VALUE_KEY, str(python_value_id))}\0"
    with closing(sqlite3.connect(readonly_uri(database), uri=True)) as connection:
        try:
            row = connection.execute(
                "SELECT record_key FROM actor_state_record "
                "WHERE partition = ? AND record_key > ? AND record_key < ? "
                "ORDER BY ordinal LIMIT 1",
                (CONTEXT_VALUE.partition.value, prefix, f"{prefix[:-1]}\x01"),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
    if row is None:
        return None
    return ResourceDigest(parse_actor_state_record_key(ActorStateRecordKey(row[0]))[-1])
