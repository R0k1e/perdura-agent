"""Lay a Context store's current records out in the partitions revision 5 kept.

Revision 6 keeps one partition per object, each kind of record under a key
that starts with its kind. A test that writes a store with the running build
and then rewrites it as an earlier release left it moves every kind back to
the partition it had, under its key without the kind.
"""

from __future__ import annotations

import json
import sqlite3
from hashlib import sha256

from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.infra.persistence.message_log.record_payload import (
    pack_record_payload,
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.released_upgrade.inbox import (
    ContextConversationInput,
)
from perdura.infra.persistence.message_log.released_upgrade.object_merge import kinds_of
from perdura.infra.persistence.message_log.released_upgrade.retired import (
    captured_payload,
    drop_retired,
    stored_under,
)
from perdura.infra.persistence.message_log.retired_partitions import RetiredPartition
from perdura.kernel.context.partitions.catalog import CONTEXT_PARTITION_CONTRACTS
from perdura.kernel.context.partitions.inbox import (
    CONTEXT_INBOX_ENTRY,
    CONTEXT_INBOX_SETTLED,
)
from perdura.kernel.context.partitions.legacy_execution import (
    CONTEXT_GOAL_RESULT_PUBLICATION,
    CONTEXT_GOAL_RESULT_VERSION,
)
from perdura.kernel.context.partitions.work import (
    CONTEXT_RESULT_PUBLICATION,
    CONTEXT_RESULT_VERSION,
)
from perdura.kernel.context.work.publications import (
    ResultStore,
    StoredResultPublication,
    StoredResultVersion,
)
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.actor_state_contracts import PartitionKind
from pydantic import BaseModel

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
    _inputs_as_revision5_kept_them(connection)
    _results_as_revision5_kept_them(connection)


def _retired_rows(
    connection: sqlite3.Connection, contract: PartitionKind
) -> list[tuple[str, int]]:
    rows = connection.execute(
        "SELECT payload_json, last_changed_position FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (stored_under(contract),),
    ).fetchall()
    drop_retired(connection, stored_under(contract))
    return [(unpack_record_payload(payload), int(changed)) for payload, changed in rows]


def _write(
    connection: sqlite3.Connection,
    partition: str,
    records: list[tuple[str, BaseModel | dict, int]],
) -> None:
    if not records:
        return
    rows = []
    for ordinal, (key, payload, changed) in enumerate(records):
        if isinstance(payload, BaseModel):
            text, digest = captured_payload(payload)
        else:
            text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
            digest = sha256(text.encode()).hexdigest()
        rows.append(
            (partition, key, ordinal, pack_record_payload(text), digest, changed)
        )
    connection.execute(
        "INSERT INTO actor_state_partition "
        "(partition, record_count, last_changed_position) VALUES (?, ?, ?)",
        (partition, len(rows), max(row[5] for row in rows)),
    )
    connection.executemany(
        "INSERT INTO actor_state_record (partition, record_key, ordinal, "
        "payload_json, payload_sha256, last_changed_position) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )


def _inputs_as_revision5_kept_them(connection: sqlite3.Connection) -> None:
    """Inbox entries back as conversation inputs, frames and Run deliveries."""

    entries = sorted(
        (
            (InboxEntry.model_validate_json(text), changed)
            for contract in (CONTEXT_INBOX_SETTLED, CONTEXT_INBOX_ENTRY)
            for text, changed in _retired_rows(connection, contract)
        ),
        key=lambda item: int(item[0].position),
    )
    if not entries:
        return
    _write(
        connection,
        RetiredPartition.CONVERSATION_INPUT.value,
        [
            (
                str(entry.message_id),
                ContextConversationInput(
                    message_id=entry.message_id,
                    source_context_id=entry.source_context_id,
                    source_message_id=entry.source_message_id,
                    channel_id=entry.channel_id,
                    position=entry.position,
                    claimed_by=None
                    if entry.claimed_by is None
                    or entry.claimed_by.kind is InputClaimKind.RUN
                    else entry.claimed_by,
                ),
                changed,
            )
            for entry, changed in entries
        ],
    )
    _write(
        connection,
        RetiredPartition.RUN_INBOX_FRAME.value,
        [(str(entry.message_id), entry.frame, changed) for entry, changed in entries],
    )
    _write(
        connection,
        RetiredPartition.RUN_INBOX_DELIVERY.value,
        [
            (
                f"{delivery.run_id}\0{entry.message_id}",
                {
                    "message_id": str(entry.message_id),
                    "phase": delivery.phase.value,
                    "position": int(entry.position),
                    "reserved_by_step_id": None,
                    "run_id": str(delivery.run_id),
                },
                changed,
            )
            for entry, changed in entries
            for delivery in entry.run_deliveries
        ],
    )


def _results_as_revision5_kept_them(connection: sqlite3.Connection) -> None:
    """Result versions and publications back in the one result store."""

    versions = [
        (StoredResultVersion.model_validate_json(text), changed)
        for contract in (CONTEXT_RESULT_VERSION, CONTEXT_GOAL_RESULT_VERSION)
        for text, changed in _retired_rows(connection, contract)
    ]
    publications = [
        (StoredResultPublication.model_validate_json(text), changed)
        for contract in (CONTEXT_RESULT_PUBLICATION, CONTEXT_GOAL_RESULT_PUBLICATION)
        for text, changed in _retired_rows(connection, contract)
    ]
    if not versions and not publications:
        return
    store = ResultStore(
        versions=tuple(
            item.version for item, _ in sorted(versions, key=lambda pair: pair[0].seq)
        ),
        completions=tuple(
            item.publication
            for item, _ in sorted(publications, key=lambda pair: pair[0].seq)
        ),
    )
    _write(
        connection,
        RetiredPartition.RESULT_STORE.value,
        [
            (
                "singleton",
                store,
                max(changed for _, changed in (*versions, *publications)),
            )
        ],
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
