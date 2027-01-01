"""Read and write a Context partition under its pre-revision-6 name.

The transforms act on the partitions as revision 5 named them, whatever this
build calls the objects their records become.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from hashlib import sha256

from perdura.abi.notice.message import INTERNAL_REVALIDATION_CONTEXT
from perdura.kernel.messaging.json_codec import canonical_model_json, parse_json_value
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel

from ..record_payload import pack_record_payload, unpack_record_payload
from ..retired_partitions import RetiredPartition
from .stored_records import record_key


def decode_retired[PayloadT: BaseModel](
    model: type[PayloadT], stored: str | bytes
) -> PayloadT:
    """What one stored record says."""

    return model.model_validate(
        parse_json_value(unpack_record_payload(stored)),
        context=INTERNAL_REVALIDATION_CONTEXT,
    )


def retired_payloads[PayloadT: BaseModel](
    connection: sqlite3.Connection,
    partition: RetiredPartition,
    model: type[PayloadT],
) -> Iterator[PayloadT]:
    """Every payload stored under a retired partition, in ordinal order."""

    for (payload,) in connection.execute(
        "SELECT payload_json FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (partition,),
    ):
        yield decode_retired(model, payload)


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
    partition: RetiredPartition,
    records: Sequence[tuple[str, BaseModel, int]],
) -> None:
    """Write records under a retired partition that holds none before.

    Each is its record key, payload and last-changed position, in the order
    their rows are to be put.
    """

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


def append_retired(
    connection: sqlite3.Connection,
    partition: str,
    key: str,
    payload: BaseModel,
    changed: LogPosition,
) -> None:
    """Add one record after a partition's others, creating the partition."""

    text, digest = captured_payload(payload)
    connection.execute(
        "INSERT INTO actor_state_partition (partition, record_count, "
        "last_changed_position) VALUES (?, 0, ?) ON CONFLICT(partition) DO NOTHING",
        (partition, changed),
    )
    connection.execute(
        "INSERT INTO actor_state_record (partition, record_key, ordinal, "
        "payload_json, payload_sha256, last_changed_position) VALUES "
        "(?, ?, (SELECT count(*) FROM actor_state_record WHERE partition = ?), "
        "?, ?, ?)",
        (
            partition,
            record_key(key),
            partition,
            pack_record_payload(text),
            digest,
            changed,
        ),
    )
    connection.execute(
        "UPDATE actor_state_partition SET record_count = record_count + 1, "
        "last_changed_position = max(last_changed_position, ?) WHERE partition = ?",
        (changed, partition),
    )


__all__ = [
    "append_retired",
    "captured_payload",
    "decode_retired",
    "drop_retired",
    "retired_payloads",
    "write_retired",
]
