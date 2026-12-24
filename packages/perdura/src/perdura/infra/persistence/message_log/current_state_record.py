"""How a stored current-state root and its records are read back and checked.

`SQLiteMessageLog` reads the whole materialization through these builders when
it opens a log. `read_current_state_record` reads a single record through the
same root checks, for a reader that needs one record of a store it does not
open as a log.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.context.configurations_in_use import configurations_in_use
from perdura.kernel.context.current_state import message_pin_sources
from perdura.kernel.context.held_messages import (
    counted_messages,
    message_pins,
    select_held_messages,
)
from perdura.kernel.context.metadata_commands import (
    CONTEXT_METADATA_CHANGED,
    ContextMetadataChanged,
)
from perdura.kernel.context.partitions.catalog import CONTEXT_PARTITION_CONTRACTS
from perdura.kernel.context.partitions.channel import CONTEXT_COMMUNICATION_CHANNEL
from perdura.kernel.context.partitions.configuration import (
    CONTEXT_RUN_CONFIGURATION,
    CONTEXT_RUN_CONFIGURATION_PART,
)
from perdura.kernel.context.partitions.legacy_execution import (
    CONTEXT_RUN,
    CONTEXT_STEP_PROMPT,
)
from perdura.kernel.context.partitions.metadata import CONTEXT_CODE_GOAL_REVISION
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorCurrentStateRoot,
    ActorStateDigest,
    ActorStateOwnerId,
    ActorStatePartialPartition,
    ActorStatePartitionDescriptor,
    ActorStatePayload,
    ActorStateRecordKey,
    ActorStateStoredRecord,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import (
    KindedPartitionDeclaration,
    PartitionKind,
)
from perdura.kernel.messaging.actor_state_partitions import (
    CONTEXT_STATE_PARTITIONS,
    INSTANCE_STATE_PARTITIONS,
    ActorStatePartition,
)
from perdura.kernel.operation.result_storage import HistoryBlob
from perdura.kernel.run.configuration_parts import StoredRunConfiguration
from perdura.primitive.identities import LogPosition, OperationId
from perdura.primitive.json import canonical_json

from .held_messages import MESSAGE_PARTITION, StoreMessageCatalog
from .message_index import POSTING_STEPS_QUERY
from .payload_bytes import decode_payload_bytes
from .prompt_reference import is_prompt_reference, resolve_prompt_reference
from .record_payload import unpack_record_payload
from .result_blobs import RESULT_BODY_PARTITIONS, hydrate_result_payload
from .schema import readonly_uri, validate_existing_store

CURRENT_STATE_ROOT_QUERY = """
SELECT scope, owner_id, position, root_sha256
FROM actor_state_root
WHERE singleton = 1
"""
CURRENT_STATE_DESCRIPTOR_QUERY = """
SELECT partition, record_count, last_changed_position
FROM actor_state_partition
ORDER BY partition
"""
CURRENT_STATE_RECORDS_QUERY = """
SELECT partition, record_key, ordinal, payload_json, payload_sha256,
       last_changed_position
FROM actor_state_record
ORDER BY partition, ordinal
"""
CURRENT_STATE_PARTITION_RECORDS_QUERY = """
SELECT partition, record_key, ordinal, payload_json, payload_sha256,
       last_changed_position
FROM actor_state_record
WHERE partition = ?
ORDER BY ordinal
"""
CURRENT_STATE_RECORD_KEYS_QUERY = """
SELECT ordinal, record_key FROM actor_state_record WHERE partition = ? ORDER BY ordinal
"""
CURRENT_STATE_RECORD_QUERY = """
SELECT partition, record_key, ordinal, payload_json, payload_sha256,
       last_changed_position
FROM actor_state_record
WHERE partition = ? AND record_key = ?
"""
RUN_CONFIGURATION_PARTITIONS = (CONTEXT_RUN_CONFIGURATION.partition,)
HIGH_WATER_QUERY = "SELECT COALESCE(MAX(seq), 0) FROM message_log"
# A store whose partitions are not the current revision's holds the shape an
# unreleased build wrote under the same revision number; it is not upgraded.
EARLIER_SHAPE_GUIDANCE = (
    "This store was written by an unreleased build in an earlier shape of its "
    "format revision and cannot be opened; create the Instance again from a "
    "copy of a released Instance, which upgrades on open"
)


def current_state_root(
    root_row: tuple[object, ...],
    descriptor_rows: tuple[tuple[object, ...], ...],
    *,
    scope: MessageScope,
    high_water: LogPosition,
    path: Path,
) -> ActorCurrentStateRoot:
    """Build and check one stored root against its scope and its log.

    Raises `ValueError` when the partition catalog is not the scope's, the root
    names another scope, its digest does not cover its descriptors, or its
    position is not the log's high water.
    """

    expected_partitions = {
        MessageScope.INSTANCE: INSTANCE_STATE_PARTITIONS,
        MessageScope.CONTEXT: CONTEXT_STATE_PARTITIONS,
    }[scope]
    actual_names = tuple(str(row[0]) for row in descriptor_rows)
    if actual_names != tuple(item.value for item in expected_partitions):
        raise ValueError(
            "current_state_root: partition catalog does not match Actor scope; "
            f"path={path} scope={scope.value!r} "
            f"expected={[item.value for item in expected_partitions]!r} "
            f"actual={list(actual_names)!r}. {EARLIER_SHAPE_GUIDANCE}"
        )
    descriptors = tuple(
        ActorStatePartitionDescriptor.model_validate(
            {
                "partition": row[0],
                "record_count": row[1],
                "last_changed_position": row[2],
            }
        )
        for row in descriptor_rows
    )
    if root_row[0] != scope.value:
        raise ValueError(
            "current_state_root: root scope mismatch; "
            f"path={path} expected={scope.value!r} actual={root_row[0]!r}"
        )
    root = ActorCurrentStateRoot.model_validate(
        {
            "scope": root_row[0],
            "owner_id": root_row[1],
            "position": root_row[2],
            "partitions": descriptors,
            "root_sha256": root_row[3],
        }
    )
    if root.position != high_water:
        raise ValueError(
            "current_state_root: root position does not equal MessageLog high "
            f"water; path={path} root_position={root.position} "
            f"high_water={high_water}"
        )
    return root


def stored_record(row: tuple[object, ...]) -> ActorStateStoredRecord:
    """Build one stored record; its payload digest is checked as it is built."""

    return ActorStateStoredRecord.model_validate(
        {
            "partition": row[0],
            "record_key": row[1],
            "ordinal": row[2],
            "payload_json": unpack_record_payload(row[3]),
            "payload_sha256": row[4],
            "last_changed_position": row[5],
        }
    )


_KINDED_PARTITIONS = frozenset(
    declaration.partition
    for declaration in CONTEXT_PARTITION_CONTRACTS
    if isinstance(declaration, KindedPartitionDeclaration)
)


def kind_prefix(key: ActorStateRecordKey) -> str | None:
    """The kind a record key names first, when it names one."""

    head, separator, _ = str(key).partition("\0")
    return head if separator and not head.startswith("absent:") else None


def _stored_keys(
    connection: sqlite3.Connection, partition: ActorStatePartition, count: int
) -> tuple[ActorStateRecordKey, ...]:
    """The key at every ordinal of a partition.

    A lost record keeps its place under a key nothing names, so the records
    after it do not move and its content can be recorded again.
    """

    keys = {
        int(ordinal): ActorStateRecordKey(key)
        for ordinal, key in connection.execute(
            CURRENT_STATE_RECORD_KEYS_QUERY, (partition.value,)
        )
    }
    if not keys.keys() <= set(range(count)):
        raise ValueError(f"{partition.value} holds more records than its count states")
    placed: list[ActorStateRecordKey] = []
    for ordinal in range(count):
        key = keys.get(ordinal)
        if key is None:
            # Kinds hold contiguous ordinals: a gap takes the kind beside it.
            beside = (
                placed[-1]
                if placed
                else next(
                    (keys[later] for later in sorted(keys) if later > ordinal), None
                )
            )
            kind = (
                None
                if beside is None or partition not in _KINDED_PARTITIONS
                else kind_prefix(beside)
            )
            key = actor_state_record_key(f"absent:{ordinal}")
            if kind is not None:
                key = ActorStateRecordKey(f"{kind}\0{key}")
        placed.append(key)
    return tuple(placed)


def read_configuration_records(
    connection: sqlite3.Connection, digests: Iterable[str]
) -> tuple[ActorStateStoredRecord, ...]:
    """The records of these Run configurations and of the parts they name.

    One the store does not hold is left out; what needs it refuses.
    """

    def read(
        contract: PartitionKind, keys: Iterable[str]
    ) -> tuple[ActorStateStoredRecord, ...]:
        rows = (
            connection.execute(
                CURRENT_STATE_RECORD_QUERY,
                (contract.partition.value, str(contract.key(key))),
            ).fetchone()
            for key in sorted(keys)
        )
        return tuple(stored_record(tuple(row)) for row in rows if row is not None)

    configurations = read(CONTEXT_RUN_CONFIGURATION, digests)
    parts = {
        digest
        for record in configurations
        if isinstance(
            stored := CONTEXT_RUN_CONFIGURATION.decode_record(record),
            StoredRunConfiguration,
        )
        for digest in stored.parts.values()
    }
    return (*configurations, *read(CONTEXT_RUN_CONFIGURATION_PART, parts))


def _hydrate_record(
    record: ActorStateStoredRecord,
    *,
    path: Path,
    owner_database: Path | None,
    connection: sqlite3.Connection,
    bodies: dict[HistoryBlob, bytes] | None = None,
) -> ActorStateStoredRecord:
    if (
        record.partition is CONTEXT_STEP_PROMPT.partition
        and CONTEXT_STEP_PROMPT.owns_key(record.record_key)
        and is_prompt_reference(record.payload_json)
    ):
        body = ActorStatePayload(
            resolve_prompt_reference(connection, record.payload_json)
        )
        return record.model_copy(
            update={
                "payload_json": body,
                "payload_sha256": ActorStateDigest(
                    sha256(body.encode("utf-8")).hexdigest()
                ),
            }
        )
    if (
        record.partition not in RESULT_BODY_PARTITIONS
        or '"value_ref":' not in record.payload_json
    ):
        return record
    payload: object = json.loads(record.payload_json)
    hydrated = hydrate_result_payload(
        payload, database=path, owner_database=owner_database, bodies=bodies
    )
    if hydrated is payload:
        return record
    encoded = ActorStatePayload(canonical_json(hydrated))
    return record.model_copy(
        update={
            "payload_json": encoded,
            "payload_sha256": ActorStateDigest(
                sha256(encoded.encode("utf-8")).hexdigest()
            ),
        }
    )


def read_current_state_on(
    connection: sqlite3.Connection,
    *,
    path: Path,
    scope: MessageScope,
    owner_database: Path | None = None,
    omitted_partitions: tuple[ActorStatePartition, ...] = (),
    unread_kinds: Mapping[ActorStatePartition, frozenset[str]] | None = None,
    held_messages: bool = False,
) -> ActorCurrentStateMaterialization:
    """Read one materialization on the caller's coherent snapshot.

    The records of `omitted_partitions` are not read; their descriptors are. Of
    the Run configurations of a Context only those in use are read. With
    `held_messages`, of a Context's Messages only those its current view holds
    are read (`perdura.kernel.context.held_messages`).
    """

    high_water_row = connection.execute(HIGH_WATER_QUERY).fetchone()
    if high_water_row is None or not isinstance(high_water_row[0], int):
        raise ValueError(f"Current-state high water is absent: {path}")
    high_water = LogPosition(high_water_row[0])
    root_row = connection.execute(CURRENT_STATE_ROOT_QUERY).fetchone()
    descriptor_rows = tuple(
        connection.execute(CURRENT_STATE_DESCRIPTOR_QUERY).fetchall()
    )
    chosen = scope is MessageScope.CONTEXT and not {
        CONTEXT_RUN.partition,
        *RUN_CONFIGURATION_PARTITIONS,
    } & set(omitted_partitions)
    holding = (
        held_messages
        and scope is MessageScope.CONTEXT
        and MESSAGE_PARTITION not in omitted_partitions
    )
    unread = dict(unread_kinds or {})
    if omitted_partitions or chosen or holding or unread:
        record_rows = tuple(
            row
            for partition in sorted(ActorStatePartition, key=lambda item: item.value)
            if partition not in omitted_partitions
            and not (chosen and partition in RUN_CONFIGURATION_PARTITIONS)
            and not (holding and partition is MESSAGE_PARTITION)
            for row in _partition_rows(connection, partition, unread.get(partition))
        )
    else:
        record_rows = tuple(connection.execute(CURRENT_STATE_RECORDS_QUERY).fetchall())
    if root_row is None:
        if high_water != LogPosition(0) or descriptor_rows or record_rows:
            raise ValueError(
                f"Current-state root is absent outside a pristine store: {path}"
            )
        return ActorCurrentStateMaterialization(root=None, records=())
    root = current_state_root(
        tuple(root_row),
        tuple(tuple(row) for row in descriptor_rows),
        scope=scope,
        high_water=high_water,
        path=path,
    )
    declared = {
        descriptor.partition: descriptor.record_count for descriptor in root.partitions
    }
    bodies: dict[HistoryBlob, bytes] = {}
    records = tuple(
        _hydrate_record(
            stored_record(tuple(row)),
            path=path,
            owner_database=owner_database,
            connection=connection,
            bodies=bodies,
        )
        for row in record_rows
    )
    partial_partitions: tuple[ActorStatePartialPartition, ...] = ()
    if chosen:
        configurations = read_configuration_records(
            connection, configurations_in_use(records)
        )
        records = tuple(
            sorted(
                (*records, *configurations),
                key=lambda record: (record.partition.value, record.ordinal),
            )
        )
        partial_partitions = tuple(
            ActorStatePartialPartition(
                partition=partition,
                record_keys=_stored_keys(connection, partition, declared[partition]),
            )
            for partition in RUN_CONFIGURATION_PARTITIONS
            if partition in declared
        )
    partial_partitions = (
        *partial_partitions,
        *(
            ActorStatePartialPartition(
                partition=partition,
                record_keys=_stored_keys(connection, partition, declared[partition]),
            )
            for partition in sorted(unread, key=lambda item: item.value)
            if partition in declared and partition not in omitted_partitions
        ),
    )
    if holding and MESSAGE_PARTITION in declared:
        held = _held_message_records(connection, records)
        records = tuple(
            sorted(
                (*records, *held),
                key=lambda record: (record.partition.value, record.ordinal),
            )
        )
        partial_partitions = tuple(
            sorted(
                (
                    *partial_partitions,
                    # The store's Message index finds any other Message by
                    # id, so the read names none of the keys it did not read.
                    ActorStatePartialPartition(
                        partition=MESSAGE_PARTITION, record_keys=()
                    ),
                ),
                key=lambda partial: partial.partition.value,
            )
        )
    posting_steps = (
        tuple(
            sorted(
                (str(context), str(step))
                for context, step in connection.execute(POSTING_STEPS_QUERY)
            )
        )
        if holding and MESSAGE_PARTITION in declared
        else None
    )
    return ActorCurrentStateMaterialization(
        root=root,
        records=records,
        partial_partitions=partial_partitions,
        message_posting_steps=posting_steps,
        omitted_partitions=tuple(
            partition for partition in omitted_partitions if partition in declared
        ),
        context_goal_revision=(
            context_goal_revision_on(connection, through=high_water)
            if scope is MessageScope.CONTEXT
            and not any(
                record.partition is CONTEXT_CODE_GOAL_REVISION.partition
                and CONTEXT_CODE_GOAL_REVISION.owns_key(record.record_key)
                for record in records
            )
            else 0
        ),
    )


_PARTITION_RECORDS_LEAVING_KINDS_QUERY = """
SELECT partition, record_key, ordinal, payload_json, payload_sha256,
       last_changed_position
FROM actor_state_record
WHERE partition = ?
  AND substr(record_key, 1, instr(record_key, char(0)) - 1)
      NOT IN (SELECT value FROM json_each(?))
ORDER BY ordinal
"""


def _partition_rows(
    connection: sqlite3.Connection,
    partition: ActorStatePartition,
    unread_kinds: frozenset[str] | None,
) -> Iterable[tuple[object, ...]]:
    """The rows of one partition, leaving out the records of some of its kinds."""

    if not unread_kinds:
        return connection.execute(
            CURRENT_STATE_PARTITION_RECORDS_QUERY, (partition.value,)
        )
    return connection.execute(
        _PARTITION_RECORDS_LEAVING_KINDS_QUERY,
        (partition.value, json.dumps(sorted(unread_kinds))),
    )


def _held_message_records(
    connection: sqlite3.Connection, records: tuple[ActorStateStoredRecord, ...]
) -> tuple[ActorStateStoredRecord, ...]:
    """The Message records the current view of these current records holds."""

    by_partition: dict[ActorStatePartition, list[ActorStateStoredRecord]] = {}
    for record in records:
        by_partition.setdefault(record.partition, []).append(record)

    def records_of(
        partition: ActorStatePartition,
    ) -> tuple[ActorStateStoredRecord, ...]:
        return tuple(by_partition.get(partition, ()))

    sources = message_pin_sources(records_of)
    catalog = StoreMessageCatalog(connection, stored_record)
    select_held_messages(
        channels=tuple(
            CONTEXT_COMMUNICATION_CHANNEL.decode_record(record)
            for record in records_of(CONTEXT_COMMUNICATION_CHANNEL.partition)
            if CONTEXT_COMMUNICATION_CHANNEL.owns_key(record.record_key)
        ),
        read_cursors=sources.read_cursors,
        pins=message_pins(sources),
        catalog=catalog,
        counted=counted_messages(sources.namespace_view),
        goal_epoch=sources.permission_goal_epoch,
    )
    return tuple(catalog.records[order] for order in sorted(catalog.records))


def context_goal_revision_on(
    connection: sqlite3.Connection, *, through: LogPosition
) -> int:
    # Earlier experimental Hosts started from zero on a legacy store. Their
    # accepted native submissions and replies retain the version they saw.
    # Count later goal changes from that version, or from Context creation
    # when this store has never accepted native work.
    anchor = connection.execute(
        """
        WITH anchors(seq) AS (
            SELECT max(seq) FROM message_log
            WHERE name = 'code_run.submitted' AND seq <= ?
            UNION ALL
            SELECT max(seq) FROM message_log
            WHERE name = 'inference.reply_recorded' AND seq <= ?
        )
        SELECT seq, data_json FROM message_log
        WHERE seq = (SELECT max(seq) FROM anchors)
        """,
        (through, through),
    ).fetchone()
    position, revision = (0, 0)
    if anchor is not None:
        position = anchor[0]
        payload = json.loads(decode_payload_bytes(anchor[1]))
        if not isinstance(payload, dict):
            raise ValueError("Native submission or reply payload is invalid")
        revision = payload.get("goal_revision", 0)
        if type(revision) is not int or revision < 0:
            raise ValueError("Native goal revision is invalid")
    edits = connection.execute(
        "SELECT data_json FROM message_log WHERE name = ? AND seq > ? AND seq <= ?",
        (str(CONTEXT_METADATA_CHANGED), position, through),
    )
    return revision + sum(
        ContextMetadataChanged.model_validate_json(
            decode_payload_bytes(frame)
        ).previous_instructions
        is not None
        for (frame,) in edits
    )


def read_current_state_partitions(
    path: Path,
    *,
    scope: MessageScope,
    partitions: tuple[ActorStatePartition, ...],
    unread_kinds: Mapping[ActorStatePartition, frozenset[str]] | None = None,
) -> ActorCurrentStateMaterialization:
    """Read selected current partitions without opening a log or loading history.

    Of a partition named in `unread_kinds`, the records of those kinds are left
    unread.
    """
    scope_partitions = {
        MessageScope.INSTANCE: INSTANCE_STATE_PARTITIONS,
        MessageScope.CONTEXT: CONTEXT_STATE_PARTITIONS,
    }[scope]
    validate_existing_store(path)
    connection = sqlite3.connect(readonly_uri(path), uri=True)
    try:
        connection.execute("BEGIN")
        return read_current_state_on(
            connection,
            path=path,
            scope=scope,
            omitted_partitions=tuple(
                sorted(
                    set(scope_partitions).difference(partitions),
                    key=lambda item: item.value,
                )
            ),
            unread_kinds=unread_kinds,
        )
    finally:
        connection.close()


class CurrentStateRecordMissing(ValueError):
    """A checked current-state root has no record under the requested key."""


def read_current_state_record(
    path: Path,
    *,
    scope: MessageScope,
    owner_id: ActorStateOwnerId,
    partition: ActorStatePartition,
    record_key: ActorStateRecordKey,
) -> ActorStateStoredRecord:
    """Read one record of a current-generation store, under its checked root.

    The root, its descriptors, the log's high water, and the record are read in
    one snapshot. The root is checked exactly as a full open checks it, the
    root must name `owner_id`, and the record must be present, within its
    partition's descriptor, and no newer than the root. The other records of
    the store are not read.
    """

    connection = sqlite3.connect(readonly_uri(path), uri=True)
    try:
        connection.execute("BEGIN")
        root_row = connection.execute(CURRENT_STATE_ROOT_QUERY).fetchone()
        descriptor_rows = tuple(
            connection.execute(CURRENT_STATE_DESCRIPTOR_QUERY).fetchall()
        )
        high_water_row = connection.execute(HIGH_WATER_QUERY).fetchone()
        record_row = connection.execute(
            CURRENT_STATE_RECORD_QUERY,
            (partition.value, str(record_key)),
        ).fetchone()
        hydrated = (
            None
            if record_row is None
            else _hydrate_record(
                stored_record(tuple(record_row)),
                path=path,
                owner_database=None,
                connection=connection,
            )
        )
    finally:
        connection.close()
    if root_row is None:
        raise ValueError(
            "read_current_state_record: store has no current-state root; "
            f"path={path} partition={partition.value!r}"
        )
    if high_water_row is None or not isinstance(high_water_row[0], int):
        raise ValueError(
            "read_current_state_record: store returned no integer high water; "
            f"path={path} row={high_water_row!r}"
        )
    root = current_state_root(
        tuple(root_row),
        tuple(tuple(row) for row in descriptor_rows),
        scope=scope,
        high_water=LogPosition(high_water_row[0]),
        path=path,
    )
    if root.owner_id != owner_id:
        raise ValueError(
            "read_current_state_record: root owner does not match requested "
            f"Actor; path={path} requested_owner={owner_id!r} "
            f"stored_owner={root.owner_id!r}"
        )
    if record_row is None or hydrated is None:
        raise CurrentStateRecordMissing(
            "read_current_state_record: record is absent; "
            f"path={path} partition={partition.value!r} record_key={record_key!r}"
        )
    record = hydrated
    descriptor = next(
        item for item in root.partitions if item.partition is record.partition
    )
    if record.ordinal >= descriptor.record_count:
        raise ValueError(
            "read_current_state_record: record ordinal lies outside its "
            f"partition descriptor; path={path} partition={partition.value!r} "
            f"ordinal={record.ordinal} record_count={descriptor.record_count}"
        )
    if record.last_changed_position > root.position:
        raise ValueError(
            "read_current_state_record: record position exceeds root; "
            f"path={path} partition={partition.value!r} "
            f"record_position={record.last_changed_position} "
            f"root_position={root.position}"
        )
    return record


def read_result_read_records(
    path: Path,
    *,
    owner_id: ActorStateOwnerId,
    through: LogPosition,
    operation_ids: frozenset[OperationId],
) -> tuple[ActorStateStoredRecord, ...]:
    """Select only recorded result reads that can prove an observed result."""
    with closing(sqlite3.connect(readonly_uri(path), uri=True)) as connection:
        wanted = {str(identity) for identity in operation_ids}
        rows = []
        for key, stored in connection.execute(
            """
            SELECT record_key, payload_json FROM actor_state_record
            WHERE partition = ? AND last_changed_position <= ?
            ORDER BY ordinal
            """,
            (ActorStatePartition.CONTEXT_OPERATION_HISTORY.value, through),
        ):
            payload = unpack_record_payload(stored)
            if "operation_id" not in payload:
                continue
            request = json.loads(payload).get("request")
            if (
                isinstance(request, dict)
                and request.get("name") == OperationOperation.RESULT_READ.value
                and isinstance(request.get("arguments"), dict)
                and request["arguments"].get("operation_id") in wanted
            ):
                rows.append((key,))
    records = tuple(
        read_current_state_record(
            path,
            scope=MessageScope.CONTEXT,
            owner_id=owner_id,
            partition=ActorStatePartition.CONTEXT_OPERATION_HISTORY,
            record_key=ActorStateRecordKey(row[0]),
        )
        for row in rows
    )
    return tuple(
        record for record in records if record.last_changed_position <= through
    )


__all__ = [
    "CURRENT_STATE_DESCRIPTOR_QUERY",
    "CURRENT_STATE_RECORDS_QUERY",
    "CURRENT_STATE_RECORD_QUERY",
    "CURRENT_STATE_ROOT_QUERY",
    "HIGH_WATER_QUERY",
    "current_state_root",
    "read_current_state_on",
    "read_current_state_record",
    "read_result_read_records",
    "stored_record",
]
