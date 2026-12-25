"""Say in each wait for a WorkItem where it was asked for, in the upgrade of a released store."""

from __future__ import annotations

import sqlite3

from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.json import JsonObject
from perdura.kernel.context.delegation import AWAIT_WORK_COMPLETION
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    context_message_version,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.messages import SYSCALL_REQUESTED, SyscallRequested
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    SchemaVersion,
)
from pydantic import TypeAdapter

from ..payload_bytes import decode_payload_bytes
from ..record_payload import pack_record_payload
from ..retired_partitions import RetiredPartition
from .retired import captured_payload, decode_retired

_JSON_OBJECT = TypeAdapter(JsonObject)


def _materialize_wait_positions(
    connection: sqlite3.Connection, owner: ContextId, through: LogPosition
) -> None:
    for partition in (
        RetiredPartition.OPERATION,
        RetiredPartition.CURRENT_OPERATION,
    ):
        for key, payload in connection.execute(
            "SELECT record_key, payload_json "
            "FROM actor_state_record WHERE partition = ? ORDER BY ordinal",
            (partition,),
        ):
            operation = decode_retired(NativeOperationRecord, payload)
            if operation.request.name != AWAIT_WORK_COMPLETION or not isinstance(
                operation.origin, CodeRunOperationOrigin
            ):
                continue
            request = connection.execute(
                "SELECT seq, schema_version, data_json FROM message_log "
                "WHERE message_id = ? AND name = ? AND seq <= ?",
                (operation.request_message_id, str(SYSCALL_REQUESTED), through),
            ).fetchone()
            if request is None:
                raise ValueError("Retained native Work wait has no committed request")
            position, version, request_payload = request
            body = _JSON_OBJECT.validate_json(decode_payload_bytes(request_payload))
            migration = CONTEXT_MESSAGE_MIGRATIONS.get(SYSCALL_REQUESTED)
            if migration is not None:
                body = migration.migrate_from(
                    body, from_version=SchemaVersion(version)
                ).payload
            elif version != context_message_version(SYSCALL_REQUESTED):
                raise ValueError("Unsupported retained Work wait request version")
            fact = SyscallRequested.model_validate(body)
            if (fact.context_id, fact.operation_id, fact.origin, fact.request.name) != (
                owner,
                operation.operation_id,
                operation.origin,
                operation.request.name,
            ) or operation.context_id != owner:
                raise ValueError(
                    "Retained Work wait request has another owner or identity"
                )
            updated = operation.model_copy(
                update={"request_position": LogPosition(position)}
            )
            payload_json, payload_sha256 = captured_payload(updated)
            connection.execute(
                "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
                "WHERE partition = ? AND record_key = ?",
                (
                    pack_record_payload(payload_json),
                    payload_sha256,
                    partition,
                    key,
                ),
            )


def materialize_wait_positions(connection: sqlite3.Connection) -> None:
    root = connection.execute(
        "SELECT scope, owner_id, position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is not None and root[0] == "context":
        owner = ContextId(root[1])
        through = LogPosition(root[2])
        _materialize_wait_positions(connection, owner, through)
