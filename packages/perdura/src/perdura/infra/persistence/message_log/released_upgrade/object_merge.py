"""Merge the remaining Context partitions into one partition per object.

Each kind's records move from the partition revision 5 kept them in to their
object's partition: the record key gains the kind as its first part, the
payload stays as it was stored, and each kind's records keep their ordinals
within the kind's band, in the order they had.
"""

from __future__ import annotations

import sqlite3

from perdura.kernel.context.partitions.catalog import CONTEXT_PARTITION_CONTRACTS
from perdura.kernel.messaging.actor_current_state import kind_band
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionContract,
    KindedPartitionDeclaration,
    PartitionKind,
    as_partition_kind,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

from .retired import stored_under

_UPDATE_BATCH = 10_000
_MERGING = "merging:"


def kinds_of(
    declaration: object,
) -> tuple[PartitionKind, ...]:
    if isinstance(declaration, KindedPartitionDeclaration):
        kinds = tuple(
            as_partition_kind(kind)
            for kind in declaration.kinds
            if isinstance(kind, ActorStatePartitionContract)
        )
        if len(kinds) != len(declaration.kinds):
            raise TypeError(
                f"A Context kind is not a partition contract: {declaration!r}"
            )
        return kinds
    if isinstance(declaration, ActorStatePartitionContract):
        return (as_partition_kind(declaration),)
    raise TypeError(f"Unknown partition declaration: {declaration!r}")


def _is_context(connection: sqlite3.Connection) -> bool:
    root = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    return root is not None and root[0] == "context"


def _stage(
    connection: sqlite3.Connection,
    target: ActorStatePartition,
    kinds: tuple[PartitionKind, ...],
) -> None:
    """Move every kind's records under a staging name for its target."""

    staging = f"{_MERGING}{target.value}"
    connection.execute(
        "INSERT INTO actor_state_partition "
        "(partition, record_count, last_changed_position) VALUES (?, 0, 0)",
        (staging,),
    )
    offset = 0
    changed = 0
    for contract in kinds:
        source = stored_under(contract)
        descriptor = connection.execute(
            "SELECT record_count, last_changed_position FROM actor_state_partition "
            "WHERE partition = ?",
            (source,),
        ).fetchone()
        if descriptor is None:
            # Older stores omit a partition until its first record.
            continue
        count, last_changed = int(descriptor[0]), int(descriptor[1])
        band = 0 if contract.kind is None else kind_band(target, f"{contract.kind}\0")
        rows = connection.execute(
            "SELECT record_key, ordinal FROM actor_state_record "
            "WHERE partition = ? ORDER BY ordinal",
            (source,),
        ).fetchall()
        # Ordinals only order a partition's records; an earlier transform may
        # have removed some, leaving gaps.
        if len(rows) != count:
            raise ValueError(
                "A partition's records differ from its count before the object "
                f"merge; partition={source!r}"
            )
        moved = [
            (
                staging,
                key if contract.kind is None else f"{contract.kind}\0{key}",
                band + int(ordinal),
                source,
                key,
            )
            for key, ordinal in rows
        ]
        for start in range(0, len(moved), _UPDATE_BATCH):
            connection.executemany(
                "UPDATE actor_state_record SET partition = ?, record_key = ?, "
                "ordinal = ? WHERE partition = ? AND record_key = ?",
                moved[start : start + _UPDATE_BATCH],
            )
        connection.execute(
            "DELETE FROM actor_state_partition WHERE partition = ?", (source,)
        )
        offset += count
        changed = max(changed, last_changed)
    connection.execute(
        "UPDATE actor_state_partition SET record_count = ?, last_changed_position = ? "
        "WHERE partition = ?",
        (offset, changed, staging),
    )


def _publish(connection: sqlite3.Connection, target: ActorStatePartition) -> None:
    staging = f"{_MERGING}{target.value}"
    count, changed = connection.execute(
        "SELECT record_count, last_changed_position FROM actor_state_partition "
        "WHERE partition = ?",
        (staging,),
    ).fetchone()
    connection.execute(
        "INSERT INTO actor_state_partition "
        "(partition, record_count, last_changed_position) VALUES (?, ?, ?)",
        (target.value, count, changed),
    )
    connection.execute(
        "UPDATE actor_state_record SET partition = ? WHERE partition = ?",
        (target.value, staging),
    )
    connection.execute(
        "DELETE FROM actor_state_partition WHERE partition = ?", (staging,)
    )


def merge_partitions(
    connection: sqlite3.Connection, targets: tuple[ActorStatePartition, ...]
) -> None:
    """Merge the retired partitions of these objects into their partitions.

    Every source moves aside under a staging name first, so an object whose
    partition keeps a retired partition's name takes it only once that
    partition is empty.
    """

    declarations = {
        declaration.partition: declaration
        for declaration in CONTEXT_PARTITION_CONTRACTS
        if declaration.partition in targets
    }
    for target in targets:
        _stage(connection, target, kinds_of(declarations[target]))
    for target in targets:
        _publish(connection, target)


def merge_context_objects(connection: sqlite3.Connection) -> None:
    """Merge every Context partition the transforms before left to merge."""

    if not _is_context(connection):
        return
    targets = tuple(
        declaration.partition
        for declaration in CONTEXT_PARTITION_CONTRACTS
        if declaration.partition is not ActorStatePartition.CONTEXT_LEGACY_EXECUTION
    )
    merge_partitions(connection, targets)
    left = sorted(
        str(name)
        for (name,) in connection.execute("SELECT partition FROM actor_state_partition")
        if str(name) not in {item.value for item in ActorStatePartition}
    )
    if left:
        raise ValueError(f"Partitions no object holds remain after the merge: {left}")


__all__ = ["kinds_of", "merge_context_objects", "merge_partitions"]
