"""Revision 4 to 5: materialize the Context's known Python byte versions."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

from perdura.abi.notice.message import INTERNAL_REVALIDATION_CONTEXT
from perdura.kernel.execution.grounded_write_gate import (
    GroundedWriteVersion,
    merge_grounded_write_versions,
    operation_grounded_write_versions,
)
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.json_codec import canonical_model_json, parse_json_value
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.json import canonical_json
from pydantic import TypeAdapter

from .generation_upgrade import register_generation_migrator
from .partition_rewrite import reseal_partition_root
from .record_payload import pack_record_payload, unpack_record_payload
from .retired_partitions import RetiredPartition

_OPERATION = TypeAdapter(NativeOperationRecord)


def _observed_versions(
    connection: sqlite3.Connection, owner_id: str
) -> Iterator[GroundedWriteVersion]:
    for key, payload, digest in connection.execute(
        "SELECT record_key, payload_json, payload_sha256 FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (RetiredPartition.OPERATION.value,),
    ):
        payload_json = unpack_record_payload(payload)
        if sha256(payload_json.encode("utf-8")).hexdigest() != digest:
            raise ValueError("A stored Operation record differs from its digest")
        operation = _OPERATION.validate_python(
            parse_json_value(payload_json), context=INTERNAL_REVALIDATION_CONTEXT
        )
        if key != actor_state_record_key(str(operation.operation_id)):
            raise ValueError("A stored Operation record is keyed by another id")
        if str(operation.context_id) != owner_id:
            raise ValueError("Grounded write Operation belongs to another Context")
        yield from operation_grounded_write_versions(operation)


def _version_key(version: GroundedWriteVersion) -> str:
    return actor_state_record_key(
        sha256(
            canonical_json([version.path, version.sha256]).encode("utf-8")
        ).hexdigest()
    )


@register_generation_migrator(from_generation=4, to_generation=5)
def materialize_grounded_write_versions(
    connection: sqlite3.Connection, _owner_database: Path
) -> None:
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
    partition = RetiredPartition.GROUNDED_WRITE_VERSION.value
    connection.execute(
        "INSERT INTO actor_state_partition "
        "(partition, record_count, last_changed_position) VALUES (?, ?, ?)",
        (partition, len(versions), position),
    )
    for ordinal, version in enumerate(versions):
        payload_json = canonical_model_json(version)
        connection.execute(
            "INSERT INTO actor_state_record "
            "(partition, record_key, ordinal, payload_json, payload_sha256, "
            "last_changed_position) VALUES (?, ?, ?, ?, ?, ?)",
            (
                partition,
                _version_key(version),
                ordinal,
                pack_record_payload(payload_json),
                sha256(payload_json.encode("utf-8")).hexdigest(),
                position,
            ),
        )
    reseal_partition_root(connection)


__all__ = ["materialize_grounded_write_versions"]
