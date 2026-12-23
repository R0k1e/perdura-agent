"""Lay a Context store's current records out in the partitions revision 5 kept.

Revision 6 keeps one partition per object, each kind of record under a key
that starts with its kind. A test that writes a store with the running build
and then rewrites it as an earlier release left it moves every kind back to
the partition it had, under its key without the kind.
"""

from __future__ import annotations

import sqlite3

from perdura.infra.persistence.message_log.revision6.object_merge import kinds_of
from perdura.infra.persistence.message_log.revision6.retired import stored_under
from perdura.kernel.context.partitions.catalog import CONTEXT_PARTITION_CONTRACTS
from perdura.kernel.messaging.actor_state_contracts import PartitionKind

_SPLITTING = "splitting:"


def split_context_objects(connection: sqlite3.Connection) -> None:
    """Move every kind of record back under the partition it had in revision 5."""

    root = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    present = {
        str(name)
        for (name,) in connection.execute("SELECT partition FROM actor_state_partition")
    }
    if "context.inbox" not in present:
        # Already laid out as revision 5 left it.
        return
    for declaration in CONTEXT_PARTITION_CONTRACTS:
        name = declaration.partition.value
        if name not in present:
            continue
        connection.execute(
            "INSERT INTO actor_state_partition "
            "(partition, record_count, last_changed_position) "
            "SELECT ?, record_count, last_changed_position FROM actor_state_partition "
            "WHERE partition = ?",
            (_SPLITTING + name, name),
        )
        connection.execute(
            "UPDATE actor_state_record SET partition = ? WHERE partition = ?",
            (_SPLITTING + name, name),
        )
        connection.execute(
            "DELETE FROM actor_state_partition WHERE partition = ?", (name,)
        )
    for declaration in CONTEXT_PARTITION_CONTRACTS:
        staged = _SPLITTING + declaration.partition.value
        rows = connection.execute(
            "SELECT record_key, last_changed_position FROM actor_state_record "
            "WHERE partition = ? ORDER BY ordinal",
            (staged,),
        ).fetchall()
        for contract in kinds_of(declaration):
            retired = stored_under(contract)
            owned = [
                (str(key), int(changed))
                for key, changed in rows
                if contract.owns_key(key)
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
                    (
                        retired,
                        key if contract.kind is None else key.split("\0", 1)[1],
                        ordinal,
                        staged,
                        key,
                    )
                    for ordinal, (key, _) in enumerate(owned)
                ],
            )
        connection.execute(
            "DELETE FROM actor_state_partition WHERE partition = ?", (staged,)
        )


_ROW_QUERY = (
    "SELECT record_key, ordinal, payload_json FROM actor_state_record "
    "WHERE partition = ? ORDER BY ordinal"
)
_COLUMNS = ("record_key", "ordinal", "payload_json")


def kind_rows(
    connection: sqlite3.Connection, contract: PartitionKind, columns: str
) -> list[tuple[object, ...]]:
    """One kind's rows in ordinal order, before or after the revision 6 merge.

    `columns` names, comma-separated, which of the record key, ordinal and
    payload each row holds.
    """

    picked = tuple(_COLUMNS.index(name.strip()) for name in columns.split(","))
    retired = stored_under(contract)
    merged = connection.execute(
        "SELECT 1 FROM actor_state_partition WHERE partition = 'context.inbox'"
    ).fetchone()
    partition = contract.partition.value if merged else retired
    return [
        tuple(row[index] for index in picked)
        for row in connection.execute(_ROW_QUERY, (partition,))
        if not merged or contract.owns_key(row[0])
    ]


def revision5_identity(partition: str, key: str) -> tuple[str, str]:
    """The partition and key revision 5 kept a revision 6 Context record under."""

    for declaration in CONTEXT_PARTITION_CONTRACTS:
        if declaration.partition.value != partition:
            continue
        for contract in kinds_of(declaration):
            if contract.owns_key(key):  # type: ignore[arg-type]
                return (
                    stored_under(contract),
                    key if contract.kind is None else key.split("\0", 1)[1],
                )
    return partition, key


__all__ = ["kind_rows", "revision5_identity", "split_context_objects"]
