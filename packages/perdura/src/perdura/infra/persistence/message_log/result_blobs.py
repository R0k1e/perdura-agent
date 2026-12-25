"""Read the value index of a Context store beside its owner."""

import sqlite3
from contextlib import closing
from pathlib import Path

from perdura.abi.execution.python_value import PythonValueId
from perdura.abi.plugin.resource import ResourceDigest
from perdura.kernel.context.rows import VALUE
from perdura.kernel.context.value_index import VALUE_KEY
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.rows import key_parts, row_key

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
    # An entry's key is this identity, a separator and the digest.
    prefix = row_key(VALUE_KEY, str(python_value_id))
    with closing(sqlite3.connect(readonly_uri(database), uri=True)) as connection:
        row = connection.execute(
            "SELECT key FROM object WHERE kind = ? AND key > ? AND key < ? "
            "ORDER BY number LIMIT 1",
            (VALUE.name, f"{prefix}\0", f"{prefix}\x01"),
        ).fetchone()
    return None if row is None else ResourceDigest(key_parts(row[0])[-1])
