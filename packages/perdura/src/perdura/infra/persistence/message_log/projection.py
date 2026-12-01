"""Auxiliary derived rows and exact canonical dependency manifests."""

import json
import sqlite3
from hashlib import sha256
from typing import Self

from perdura.kernel.context.change_coverage import ChangedContextRecord
from perdura.kernel.instance.context_provisioning_definitions import (
    CONTEXT_PROVISIONING,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateOwnerId,
    ActorStateRecordKey,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import ContextId, LogPosition, MessageId, RunId
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .payload_bytes import decode_payload_bytes

PROJECTION_FORMAT = "perdura.run-measurements/1"
PROJECTION_TABLE = "run_projection"
PROJECTION_TABLE_SQL = """
CREATE TABLE run_projection (
    context_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    provisioning_message_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    PRIMARY KEY (context_id, run_id)
)
"""
PROJECTION_ENTRY_CAPACITY = 32
PROJECTION_BYTE_CAPACITY = 64 * 1024 * 1024


class ProjectionRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    partition: ActorStatePartition
    key: ActorStateRecordKey
    ordinal: int = Field(ge=0)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ProjectionBasis(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_id: ActorStateOwnerId
    position: LogPosition = Field(ge=1)
    message_id: MessageId
    records: tuple[ProjectionRecord, ...]

    @model_validator(mode="after")
    def unique_keys(self) -> Self:
        keys = {(row.partition, row.key) for row in self.records}
        if len(keys) != len(self.records):
            raise ValueError("Projection dependencies require unique record keys")
        return self

    def changes_since(
        self, previous: "ProjectionBasis"
    ) -> tuple[ChangedContextRecord, ...]:
        before = {(row.partition, row.key): row for row in previous.records}
        after = {(row.partition, row.key): row for row in self.records}
        return tuple(
            ChangedContextRecord(partition=partition, key=key)
            for partition, key in sorted(before.keys() | after.keys())
            if before.get((partition, key)) != after.get((partition, key))
        )


class StoredProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    provisioning_message_id: MessageId
    payload_json: str
    payload_sha256: str

    def intact(self) -> bool:
        return (
            sha256(self.payload_json.encode("utf-8")).hexdigest() == self.payload_sha256
        )


def read_projection_basis_on(
    connection: sqlite3.Connection,
    position: LogPosition,
) -> ProjectionBasis | None:
    root = connection.execute(
        "SELECT owner_id, position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[1] != position or position < 1:
        return None
    anchor = connection.execute(
        "SELECT message_id FROM message_log WHERE seq = ?", (position,)
    ).fetchone()
    if anchor is None:
        return None
    rows = connection.execute(
        "SELECT partition, record_key, ordinal, payload_sha256 "
        "FROM actor_state_record ORDER BY partition, ordinal"
    ).fetchall()
    return ProjectionBasis(
        owner_id=ActorStateOwnerId(root[0]),
        position=position,
        message_id=MessageId(anchor[0]),
        records=tuple(
            ProjectionRecord.model_validate(
                dict(zip(("partition", "key", "ordinal", "digest"), row, strict=True))
            )
            for row in rows
        ),
    )


def write_projection_on(
    connection: sqlite3.Connection,
    entry: StoredProjection,
    run_ids: tuple[RunId, ...],
) -> None:
    if not entry.intact():
        raise ValueError("Cannot persist a projection with a broken digest")
    # Deletion and this conditional insert serialize on the same connection.
    # A late observation can never recreate bytes after the provisioning tombstone.
    live = connection.execute(
        "SELECT data_json FROM message_log WHERE message_id = ? AND name = ?",
        (entry.provisioning_message_id, str(CONTEXT_PROVISIONING)),
    ).fetchone()
    if (
        live is None
        or json.loads(decode_payload_bytes(live[0])).get("context_id")
        != entry.context_id
    ):
        return
    connection.execute(
        "DELETE FROM run_projection WHERE context_id = ? AND run_id NOT IN "
        "(SELECT value FROM json_each(?))",
        (entry.context_id, json.dumps(run_ids)),
    )
    connection.execute(
        "DELETE FROM run_projection WHERE context_id = ? AND run_id = ?",
        (entry.context_id, entry.run_id),
    )
    if len(entry.payload_json.encode("utf-8")) <= PROJECTION_BYTE_CAPACITY:
        connection.execute(
            "INSERT INTO run_projection "
            "(context_id, run_id, provisioning_message_id, payload_json, payload_sha256) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                entry.context_id,
                entry.run_id,
                entry.provisioning_message_id,
                entry.payload_json,
                entry.payload_sha256,
            ),
        )
    connection.execute(
        "DELETE FROM run_projection WHERE rowid IN ("
        "SELECT rowid FROM (SELECT rowid, ROW_NUMBER() OVER (ORDER BY rowid DESC) AS n, "
        "SUM(length(CAST(payload_json AS BLOB))) OVER (ORDER BY rowid DESC) AS bytes "
        "FROM run_projection) WHERE n > ? OR bytes > ?)",
        (PROJECTION_ENTRY_CAPACITY, PROJECTION_BYTE_CAPACITY),
    )
