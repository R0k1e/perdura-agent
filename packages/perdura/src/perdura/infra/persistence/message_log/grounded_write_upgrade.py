"""Revision 4 to 5: materialize the Context's known Python byte versions."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

from perdura.kernel.context.partitions.operation_history import CONTEXT_OPERATION
from perdura.kernel.context.partitions.resource import CONTEXT_GROUNDED_WRITE_VERSION
from perdura.kernel.execution.grounded_write_gate import (
    GroundedWriteVersion,
    merge_grounded_write_versions,
    operation_grounded_write_versions,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateDigest,
    ActorStatePayload,
    ActorStateRecordKey,
    ActorStateRecordValue,
    ActorStateStoredRecord,
)
from perdura.primitive.identities import LogPosition

from .generation_upgrade import register_generation_migrator
from .partition_rewrite import reseal_partition_root
from .record_payload import pack_record_payload, unpack_record_payload


def _observed_versions(
    connection: sqlite3.Connection, owner_id: str
) -> Iterator[GroundedWriteVersion]:
    for key, ordinal, payload, digest, position in connection.execute(
        "SELECT record_key, ordinal, payload_json, payload_sha256, "
        "last_changed_position FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (CONTEXT_OPERATION.partition.value,),
    ):
        record = ActorStateStoredRecord(
            partition=CONTEXT_OPERATION.partition,
            record_key=ActorStateRecordKey(key),
            ordinal=ordinal,
            payload_json=ActorStatePayload(unpack_record_payload(payload)),
            payload_sha256=ActorStateDigest(digest),
            last_changed_position=LogPosition(position),
        )
        operation = CONTEXT_OPERATION.decode_record(record)
        if str(operation.context_id) != owner_id:
            raise ValueError("Grounded write Operation belongs to another Context")
        yield from operation_grounded_write_versions(operation)


@register_generation_migrator(from_generation=4, to_generation=5)
def materialize_grounded_write_versions(connection: sqlite3.Connection) -> None:
    """Build the projection once during storage admission, without replay."""

    _materialize_context_projection(connection)
    connection.execute("PRAGMA user_version = 5")


def _materialize_context_projection(connection: sqlite3.Connection) -> None:
    root = connection.execute(
        "SELECT scope, owner_id, position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    _, owner_id, position = root
    versions = merge_grounded_write_versions(
        (), _observed_versions(connection, owner_id)
    )
    partition = CONTEXT_GROUNDED_WRITE_VERSION.partition
    connection.execute(
        "INSERT INTO actor_state_partition "
        "(partition, record_count, last_changed_position) VALUES (?, ?, ?)",
        (partition.value, len(versions), position),
    )
    segment = CONTEXT_GROUNDED_WRITE_VERSION.segment(versions)
    for ordinal in range(len(versions)):
        key, payload = segment.record_at(ordinal)
        record = ActorStateRecordValue.capture(
            partition=partition, record_key=key, ordinal=ordinal, payload=payload
        )
        connection.execute(
            "INSERT INTO actor_state_record "
            "(partition, record_key, ordinal, payload_json, payload_sha256, "
            "last_changed_position) VALUES (?, ?, ?, ?, ?, ?)",
            (
                partition.value,
                str(record.record_key),
                record.ordinal,
                pack_record_payload(str(record.payload_json)),
                str(record.payload_sha256),
                position,
            ),
        )
    reseal_partition_root(connection)


__all__ = ["materialize_grounded_write_versions"]
