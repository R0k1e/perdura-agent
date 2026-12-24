"""Read the records of a released store as the JSON that its release wrote.

Nothing here knows how this build names, groups or decodes an object, so the
conversion keeps reading released stores whatever the current form becomes.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from hashlib import sha256
from typing import NamedTuple

from perdura.primitive.identities import LogPosition

from ..record_payload import unpack_record_payload

RELEASED_TABLES = ("actor_state_record", "actor_state_partition", "actor_state_root")


class ReleasedOwner(NamedTuple):
    scope: str
    owner_id: str
    position: LogPosition


class ReleasedRecord(NamedTuple):
    key: str
    body: str
    changed: LogPosition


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


__all__ = [
    "RELEASED_TABLES",
    "ReleasedOwner",
    "ReleasedRecord",
    "released_owner",
    "released_partitions",
    "released_records",
]
