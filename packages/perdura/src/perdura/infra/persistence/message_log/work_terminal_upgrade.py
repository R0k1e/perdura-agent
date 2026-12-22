"""Revision 6 to 7: index actual Work terminals and native wait positions."""

from __future__ import annotations

import sqlite3

from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.json import JsonObject
from perdura.kernel.context.current_state_contracts import (
    CONTEXT_CURRENT_OPERATION,
    CONTEXT_OPERATION,
)
from perdura.kernel.context.delegation import AWAIT_WORK_COMPLETION
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    context_message_version,
)
from perdura.kernel.context.work.messages import WORK_CANCELLED, WORK_COMPLETED
from perdura.kernel.context.work.models import WorkCancelled, WorkCompleted
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.messaging.actor_current_state import (
    ActorStateDigest,
    ActorStatePayload,
    ActorStateRecordKey,
    ActorStateRecordValue,
    ActorStateStoredRecord,
)
from perdura.kernel.syscall.messages import SYSCALL_REQUESTED, SyscallRequested
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import TypeAdapter

from .generation_upgrade import register_generation_migrator
from .payload_bytes import decode_payload_bytes
from .record_payload import pack_record_payload, unpack_record_payload
from .work_terminal import (
    WORK_TERMINAL_INDEX_SQL,
    WORK_TERMINAL_TABLE_SQL,
    write_work_terminal_on,
)

_JSON_OBJECT = TypeAdapter(JsonObject)


def _materialize_terminals(
    connection: sqlite3.Connection, owner: ContextId, through: LogPosition
) -> None:
    connection.execute(WORK_TERMINAL_TABLE_SQL)
    connection.execute(WORK_TERMINAL_INDEX_SQL)
    for position, message_id, name, at, version, payload in connection.execute(
        "SELECT seq, message_id, name, occurred_at, schema_version, data_json "
        "FROM message_log WHERE name IN (?, ?) AND seq <= ? ORDER BY seq",
        (str(WORK_COMPLETED), str(WORK_CANCELLED), through),
    ):
        message_name = WORK_COMPLETED if name == str(WORK_COMPLETED) else WORK_CANCELLED
        model = WorkCompleted if message_name == WORK_COMPLETED else WorkCancelled
        body = _JSON_OBJECT.validate_json(decode_payload_bytes(payload))
        migration = CONTEXT_MESSAGE_MIGRATIONS.get(message_name)
        if migration is not None:
            body = migration.migrate_from(
                body, from_version=SchemaVersion(version)
            ).payload
        elif version != context_message_version(message_name):
            raise ValueError("Unsupported retained Work terminal version")
        fact = model.model_validate(body)
        write_work_terminal_on(
            connection,
            WorkTerminal.from_fact(
                context_id=owner,
                position=LogPosition(position),
                message_id=MessageId(message_id),
                occurred_at=OccurredAt(at),
                fact=fact,
            ),
        )


def _materialize_wait_positions(
    connection: sqlite3.Connection, owner: ContextId, through: LogPosition
) -> None:
    for contract in (CONTEXT_OPERATION, CONTEXT_CURRENT_OPERATION):
        for key, ordinal, payload, digest, last_changed in connection.execute(
            "SELECT record_key, ordinal, payload_json, payload_sha256, last_changed_position "
            "FROM actor_state_record WHERE partition = ? ORDER BY ordinal",
            (contract.partition.value,),
        ):
            record = ActorStateStoredRecord(
                partition=contract.partition,
                record_key=ActorStateRecordKey(key),
                ordinal=ordinal,
                payload_json=ActorStatePayload(unpack_record_payload(payload)),
                payload_sha256=ActorStateDigest(digest),
                last_changed_position=LogPosition(last_changed),
            )
            operation = contract.decode_record(record)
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
            _, value = contract.segment((updated,)).record_at(0)
            captured = ActorStateRecordValue.capture(
                partition=contract.partition,
                record_key=record.record_key,
                ordinal=record.ordinal,
                payload=value,
            )
            connection.execute(
                "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
                "WHERE partition = ? AND record_key = ?",
                (
                    pack_record_payload(str(captured.payload_json)),
                    str(captured.payload_sha256),
                    contract.partition.value,
                    key,
                ),
            )


@register_generation_migrator(from_generation=6, to_generation=7)
def materialize_work_terminal_index(connection: sqlite3.Connection) -> None:
    root = connection.execute(
        "SELECT scope, owner_id, position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is not None and root[0] == "context":
        owner = ContextId(root[1])
        through = LogPosition(root[2])
        _materialize_terminals(connection, owner, through)
        _materialize_wait_positions(connection, owner, through)
    connection.execute("PRAGMA user_version = 7")
