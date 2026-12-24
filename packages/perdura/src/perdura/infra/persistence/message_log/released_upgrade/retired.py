"""Read and write a Context partition under its pre-revision-6 name.

The transforms before the object merge act on the partitions as revision 5
named them; each current kind contract still names the partition its records
were stored under then, and decodes their payloads.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from hashlib import sha256

from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionContract,
    PartitionKind,
)
from perdura.kernel.messaging.json_codec import canonical_model_json
from pydantic import BaseModel

from ..record_payload import pack_record_payload, unpack_record_payload


def stored_under(contract: PartitionKind) -> str:
    """The partition name a kind's records had before the upgrade."""

    name = contract.retired_partition
    if name is None:
        raise ValueError(
            f"Partition kind names no retired partition: {contract.partition.value}"
        )
    return name


def retired_payloads[PayloadT: BaseModel](
    connection: sqlite3.Connection,
    contract: ActorStatePartitionContract[PayloadT],
) -> Iterator[PayloadT]:
    """Every payload stored under a kind's retired partition, in ordinal order."""

    for (payload,) in connection.execute(
        "SELECT payload_json FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (stored_under(contract),),
    ):
        yield contract.decode_payload(unpack_record_payload(payload))


def captured_payload(payload: BaseModel) -> tuple[str, str]:
    """The canonical payload text a record stores, and its digest."""

    text = canonical_model_json(payload)
    return text, sha256(text.encode("utf-8")).hexdigest()


def drop_retired(connection: sqlite3.Connection, partition: str) -> None:
    """Delete a retired partition with every record it holds."""

    connection.execute(
        "DELETE FROM actor_state_record WHERE partition = ?", (partition,)
    )
    connection.execute(
        "DELETE FROM actor_state_partition WHERE partition = ?", (partition,)
    )


def write_retired(
    connection: sqlite3.Connection,
    contract: PartitionKind,
    records: Sequence[tuple[str, BaseModel, int]],
) -> None:
    """Write a kind's records under its retired partition, for the object merge.

    Each is its record key, payload and last-changed position, in the order
    the kind's projection reads them. The partition holds nothing before.
    """

    partition = stored_under(contract)
    if connection.execute(
        "SELECT 1 FROM actor_state_partition WHERE partition = ?", (partition,)
    ).fetchone():
        raise ValueError(f"A retired partition is written twice: {partition!r}")
    if not records:
        return
    rows = []
    for ordinal, (key, payload, changed) in enumerate(records):
        text, digest = captured_payload(payload)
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


__all__ = [
    "captured_payload",
    "drop_retired",
    "retired_payloads",
    "stored_under",
    "write_retired",
]
