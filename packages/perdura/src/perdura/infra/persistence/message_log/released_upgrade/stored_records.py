"""Read the records of a released store as the JSON that its release wrote.

Nothing here knows how this build names, groups or decodes an object, so the
conversion keeps reading released stores whatever the current form becomes.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from hashlib import sha256
from typing import NamedTuple

from perdura.primitive.identities import LogPosition
from perdura.primitive.json import canonical_json
from pydantic import JsonValue, TypeAdapter

from ..record_payload import pack_record_payload, unpack_record_payload

type StoredJson = Mapping[str, JsonValue]
_OBJECT = TypeAdapter(dict[str, JsonValue])

RELEASED_TABLES = ("actor_state_record", "actor_state_partition", "actor_state_root")


class ReleasedOwner(NamedTuple):
    scope: str
    owner_id: str
    position: LogPosition


class ReleasedRecord(NamedTuple):
    key: str
    body: str
    changed: LogPosition

    @property
    def fields(self) -> dict[str, JsonValue]:
        return _OBJECT.validate_json(self.body)


def released_owner(connection: sqlite3.Connection) -> ReleasedOwner | None:
    """Whose store this is; None once its records have become rows."""

    if (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'actor_state_root'"
        ).fetchone()
        is None
    ):
        return None
    row = connection.execute(
        "SELECT scope, owner_id, position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    return (
        None
        if row is None
        else ReleasedOwner(str(row[0]), str(row[1]), LogPosition(row[2]))
    )


def released_partitions(connection: sqlite3.Connection) -> frozenset[str]:
    return frozenset(
        str(name)
        for (name,) in connection.execute("SELECT partition FROM actor_state_partition")
    )


def released_records(
    connection: sqlite3.Connection, partition: str
) -> Iterator[ReleasedRecord]:
    """The records of one partition in their stored order, each one checked."""

    for key, payload, digest, changed in connection.execute(
        "SELECT record_key, payload_json, payload_sha256, last_changed_position "
        "FROM actor_state_record WHERE partition = ? ORDER BY ordinal",
        (partition,),
    ):
        body = unpack_record_payload(payload)
        if sha256(body.encode("utf-8")).hexdigest() != digest:
            raise ValueError(
                f"A stored record is damaged; partition={partition!r} key={key!r}"
            )
        yield ReleasedRecord(str(key), body, LogPosition(changed))


def record_key(*parts: str) -> str:
    """A key of several parts, escaped as the releases escaped them."""

    return "\0".join(part.replace("\\", "\\\\").replace("\0", "\\0") for part in parts)


def _encoded(body: StoredJson) -> tuple[str | bytes, str]:
    text = canonical_json(dict(body))
    return pack_record_payload(text), sha256(text.encode("utf-8")).hexdigest()


def rewrite_record(
    connection: sqlite3.Connection,
    partition: str,
    key: str,
    body: StoredJson,
    *,
    new_key: str | None = None,
) -> None:
    """Replace what one record says, in its place."""

    connection.execute(
        "UPDATE actor_state_record SET record_key = ?, payload_json = ?, "
        "payload_sha256 = ? WHERE partition = ? AND record_key = ?",
        (new_key or key, *_encoded(body), partition, key),
    )


def add_partition(
    connection: sqlite3.Connection,
    partition: str,
    records: Sequence[tuple[str, StoredJson]],
    *,
    changed: LogPosition,
) -> None:
    """Write records under a name that holds none yet, in this order."""

    if not records:
        return
    connection.execute(
        "INSERT INTO actor_state_partition "
        "(partition, record_count, last_changed_position) VALUES (?, ?, ?)",
        (partition, len(records), changed),
    )
    connection.executemany(
        "INSERT INTO actor_state_record (partition, record_key, ordinal, "
        "payload_json, payload_sha256, last_changed_position) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (partition, key, ordinal, *_encoded(body), changed)
            for ordinal, (key, body) in enumerate(records)
        ],
    )


def delete_records(
    connection: sqlite3.Connection, partition: str, keys: Collection[str]
) -> None:
    """Remove records by key; the others keep their order, and so their ordinals."""

    if not keys:
        return
    connection.executemany(
        "DELETE FROM actor_state_record WHERE partition = ? AND record_key = ?",
        ((partition, key) for key in keys),
    )
    connection.execute(
        "UPDATE actor_state_partition SET "
        "record_count = (SELECT COUNT(*) FROM actor_state_record WHERE partition = ?), "
        "last_changed_position = (SELECT position FROM actor_state_root) "
        "WHERE partition = ?",
        (partition, partition),
    )


def drop_partition(connection: sqlite3.Connection, partition: str) -> None:
    connection.execute(
        "DELETE FROM actor_state_record WHERE partition = ?", (partition,)
    )
    connection.execute(
        "DELETE FROM actor_state_partition WHERE partition = ?", (partition,)
    )


__all__ = [
    "RELEASED_TABLES",
    "ReleasedOwner",
    "ReleasedRecord",
    "add_partition",
    "delete_records",
    "drop_partition",
    "record_key",
    "released_owner",
    "released_partitions",
    "released_records",
    "rewrite_record",
]
