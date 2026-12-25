"""The `object` table: every object of a store is one row of it."""

from __future__ import annotations

import sqlite3
import zlib
from collections.abc import Iterator
from functools import cached_property
from pathlib import Path
from typing import Final

from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, StoredRow
from perdura.kernel.resource.errors import ResourceCorrupt
from perdura.primitive.identities import LogPosition

from .record_payload import pack_record_payload, unpack_record_payload
from .result_bodies import stored_body, whole_body

OBJECT_TABLE = "object"
OBJECT_LOOKUP_TABLE = "object_lookup"
OBJECT_TABLES = (OBJECT_TABLE, OBJECT_LOOKUP_TABLE)

# `number` is the order rows were first put in; a later put keeps it. A lookup
# row holds one declared lookup value of one object. `checksum` covers the kind,
# the key and the body of a row, so bytes no Command wrote are noticed when the
# row is read.
OBJECT_SCHEMA_SQL = {
    OBJECT_TABLE: """
CREATE TABLE object (
    number INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (length(kind) >= 1),
    key TEXT NOT NULL CHECK (length(key) >= 1),
    body BLOB NOT NULL CHECK (length(body) >= 2),
    checksum INTEGER NOT NULL,
    changed INTEGER NOT NULL CHECK (changed >= 0),
    UNIQUE (kind, key)
)
""",
    "idx_object_kind": "CREATE INDEX idx_object_kind ON object (kind)",
    OBJECT_LOOKUP_TABLE: """
CREATE TABLE object_lookup (
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    number INTEGER NOT NULL,
    PRIMARY KEY (kind, name, value, number)
) WITHOUT ROWID
""",
    "idx_object_lookup_number": (
        "CREATE INDEX idx_object_lookup_number ON object_lookup (number)"
    ),
}

_MAX_NUMBER = 2**63 - 1
_KIND_PAGE_SQL: Final[str] = """
SELECT number, key, body, checksum FROM object
WHERE kind = ? AND number > ? AND number < ?
ORDER BY number {order} LIMIT ?
"""
# CROSS JOIN fixes the order: the lookup's index bounds what is read.
_LOOKUP_PAGE_SQL: Final[str] = """
SELECT o.number, o.key, o.body, o.checksum
FROM object_lookup AS l CROSS JOIN object AS o ON o.number = l.number
WHERE l.kind = ? AND l.name = ? AND l.value = ? AND l.number > ? AND l.number < ?
ORDER BY l.number {order} LIMIT ?
"""
_LOOKUP_COUNT_SQL: Final[str] = """
SELECT count(*) FROM object_lookup
WHERE kind = ? AND name = ? AND value = ? AND number > ?
"""
_LOOKUP_KEYS_SQL: Final[str] = """
SELECT o.number, o.key
FROM object_lookup AS l CROSS JOIN object AS o ON o.number = l.number
WHERE l.kind = ? AND l.name = ? AND l.value = ? ORDER BY l.number
"""


_PACKED = b"\x01"


def stored_row(kind: str, key: str, body: str) -> tuple[bytes, int]:
    """The body as stored, a packed frame or plain text, and the row's checksum."""

    packed = pack_record_payload(body)
    raw = packed if isinstance(packed, bytes) else packed.encode("utf-8")
    return raw, _checksum(kind, key, body)


def _checksum(kind: str, key: str, body: str) -> int:
    return zlib.crc32(body.encode("utf-8"), zlib.crc32(f"{kind}\0{key}\0".encode()))


def _read_row(
    number: int, kind: str, key: str, raw: object, checksum: int, database: Path
) -> StoredRow:
    try:
        if not isinstance(raw, bytes):
            raise ValueError("The body is not stored as bytes")
        body = (
            unpack_record_payload(raw)
            if raw.startswith(_PACKED)
            else raw.decode("utf-8")
        )
        if _checksum(kind, key, body) != checksum:
            raise ValueError("The row differs from its checksum")
        body = whole_body(body, database=database)
    except (ValueError, ResourceCorrupt) as error:
        raise StoredRowInvalid(kind=kind, key=key, reason=str(error)) from error
    return StoredRow(number, kind, key, body)


class SQLiteRows:
    """The rows of one store on one connection, inside its open transaction."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        changed: LogPosition,
        *,
        owner_database: Path | None = None,
    ) -> None:
        self._connection = connection
        # The store a scratch copy was made of: its files stay beside it.
        self._owner_database = owner_database
        # What a row written here says of when it last changed.
        self._changed = int(changed)

    @cached_property
    def _database(self) -> Path:
        """The store's file. Results too large for a row are files beside it."""

        if self._owner_database is not None:
            return self._owner_database
        return Path(
            next(
                str(path)
                for _number, name, path in self._connection.execute(
                    "PRAGMA database_list"
                )
                if name == "main"
            )
        )

    def get(self, kind: str, key: str) -> StoredRow | None:
        row = self._connection.execute(
            "SELECT number, body, checksum FROM object WHERE kind = ? AND key = ?",
            (kind, key),
        ).fetchone()
        if row is None:
            return None
        return _read_row(row[0], kind, key, row[1], row[2], self._database)

    def select(self, kind: str, page: RowPage) -> Iterator[StoredRow]:
        order = "DESC" if page.newest_first else "ASC"
        bounds = (
            0 if page.after is None else page.after,
            _MAX_NUMBER if page.before is None else page.before,
            -1 if page.limit is None else page.limit,
        )
        if page.lookup is None:
            sql, values = _KIND_PAGE_SQL, (kind, *bounds)
        else:
            sql, values = _LOOKUP_PAGE_SQL, (kind, *page.lookup, *bounds)
        for number, key, body, checksum in self._connection.execute(
            sql.format(order=order), values
        ).fetchall():
            yield _read_row(number, kind, key, body, checksum, self._database)

    def kinds(self) -> Iterator[str]:
        for (kind,) in self._connection.execute("SELECT DISTINCT kind FROM object"):
            yield str(kind)

    def values(self, kind: str, lookup: str) -> Iterator[str]:
        # The primary key of the lookups holds the value: no row is read.
        for (value,) in self._connection.execute(
            "SELECT value FROM object_lookup WHERE kind = ? AND name = ?",
            (kind, lookup),
        ):
            yield value

    def count(self, kind: str, lookup: tuple[str, str], after: int) -> int:
        found = self._connection.execute(_LOOKUP_COUNT_SQL, (kind, *lookup, after))
        return int(found.fetchone()[0])

    def keys(self, kind: str, lookup: tuple[str, str]) -> Iterator[tuple[int, str]]:
        yield from self._connection.execute(
            _LOOKUP_KEYS_SQL, (kind, *lookup)
        ).fetchall()

    def put(
        self, kind: str, key: str, body: str, lookups: tuple[tuple[str, str], ...]
    ) -> None:
        body = stored_body(body, database=self._database)
        number = self._connection.execute(
            "INSERT INTO object (kind, key, body, checksum, changed) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (kind, key) DO UPDATE SET "
            "body = excluded.body, checksum = excluded.checksum, "
            "changed = excluded.changed RETURNING number",
            (kind, key, *stored_row(kind, key, body), self._changed),
        ).fetchone()[0]
        held = set(
            self._connection.execute(
                "SELECT name, value FROM object_lookup WHERE number = ?", (number,)
            )
        )
        wanted = set(lookups)
        self._connection.executemany(
            "DELETE FROM object_lookup "
            "WHERE kind = ? AND name = ? AND value = ? AND number = ?",
            [(kind, name, value, number) for name, value in held - wanted],
        )
        self._connection.executemany(
            "INSERT INTO object_lookup (kind, name, value, number) VALUES (?, ?, ?, ?)",
            [(kind, name, value, number) for name, value in wanted - held],
        )

    def delete(self, kind: str, key: str) -> None:
        deleted = self._connection.execute(
            "DELETE FROM object WHERE kind = ? AND key = ? RETURNING number",
            (kind, key),
        ).fetchone()
        if deleted is None:
            raise ValueError(f"No row to delete; kind={kind!r} key={key!r}")
        self._connection.execute(
            "DELETE FROM object_lookup WHERE number = ?", (deleted[0],)
        )


__all__ = [
    "OBJECT_LOOKUP_TABLE",
    "OBJECT_SCHEMA_SQL",
    "OBJECT_TABLE",
    "OBJECT_TABLES",
    "SQLiteRows",
    "stored_row",
]
