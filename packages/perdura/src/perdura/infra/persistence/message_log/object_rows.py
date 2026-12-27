"""The `object` table: every object of a store is one row of it."""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from functools import cached_property
from itertools import chain
from pathlib import Path
from types import MappingProxyType
from typing import Final, NamedTuple

from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, StoredRow
from perdura.kernel.resource.errors import ResourceCorrupt
from perdura.primitive.identities import LogPosition

from .bound_rows import bound_rows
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
SELECT o.number, o.key, o.body, o.checksum FROM object AS o
WHERE o.kind = ? AND o.number > ? AND o.number < ?{besides}
ORDER BY o.number {order} LIMIT ?
"""
# CROSS JOIN reads each wanted row by its key.
_NAMED_SQL: Final[str] = """
SELECT o.number, o.key, o.body, o.checksum
FROM json_each(?) AS wanted CROSS JOIN object AS o
ON o.kind = ? AND o.key = wanted.value
"""
_KINDS_SQL: Final[str] = (
    "SELECT kind, number, key, body, checksum FROM object WHERE kind IN ({places})"
)
# CROSS JOIN fixes the order: the lookup's index bounds what is read.
_LOOKUP_PAGE_SQL: Final[str] = """
SELECT o.number, o.key, o.body, o.checksum
FROM object_lookup AS l CROSS JOIN object AS o ON o.number = l.number
WHERE l.kind = ? AND l.name = ? AND l.value = ? AND l.number > ? AND l.number < ?
    {besides}
ORDER BY l.number {order} LIMIT ?
"""
_LOOKUP_COUNT_SQL: Final[str] = """
SELECT count(*) FROM object_lookup AS l
WHERE l.kind = ? AND l.name = ? AND l.value = ? AND l.number > ?{besides}
"""
# The primary key of the lookups says whether a row has one.
_BESIDES_SQL: Final[str] = """
    AND NOT EXISTS (
        SELECT 1 FROM object_lookup AS b
        WHERE b.kind = {row}.kind AND b.name = ? AND b.value = ?
            AND b.number = {row}.number
    )"""
_LOOKUP_KEYS_SQL: Final[str] = """
SELECT o.number, o.key
FROM object_lookup AS l CROSS JOIN object AS o ON o.number = l.number
WHERE l.kind = ? AND l.name = ? AND l.value = ? ORDER BY l.number
"""


# What the writes of one Command depend on, asked once. CROSS JOIN reads each
# wanted row by its key.
_HELD_SQL: Final[str] = """
WITH wanted (kind, key, unread) AS (VALUES {rows})
SELECT o.kind, o.key, o.number, CASE WHEN wanted.unread THEN o.body END, o.checksum,
    (SELECT json_group_array(json_array(l.name, l.value))
     FROM object_lookup AS l WHERE l.number = o.number)
FROM wanted CROSS JOIN object AS o ON o.kind = wanted.kind AND o.key = wanted.key
"""
_COMMITTED_SQL: Final[str] = """
SELECT NULL, message_id, NULL, command_id, NULL, NULL
FROM message_log WHERE message_id IN (SELECT value FROM json_each(?))
"""
_PUT_SQL: Final[str] = """
INSERT INTO object (kind, key, body, checksum, changed) VALUES {rows}
ON CONFLICT (kind, key) DO UPDATE SET
    body = excluded.body, checksum = excluded.checksum, changed = excluded.changed
RETURNING kind, key, number
"""
_DELETE_SQL: Final[str] = "DELETE FROM object WHERE number IN (VALUES {rows})"
_LOOKUP_INSERT_SQL: Final[str] = (
    "INSERT INTO object_lookup (kind, name, value, number) VALUES {rows}"
)
_LOOKUP_DELETE_SQL: Final[str] = (
    "DELETE FROM object_lookup WHERE (kind, name, value, number) IN (VALUES {rows})"
)

type _Identity = tuple[str, str]
# A row of a kind as its columns hold it: number, key, body and checksum.
type RawRow = tuple[int, str, object, int]
_NO_LOOKUPS: Final = frozenset[tuple[str, str]]()
_NOTHING_READ: Final[Mapping[_Identity, StoredRow | None]] = MappingProxyType({})


class _Put(NamedTuple):
    """A row to store: its whole body and the values it is found by."""

    body: str
    lookups: frozenset[tuple[str, str]]


class _Held(NamedTuple):
    """A stored row that is about to be replaced; no body if nobody needs it."""

    number: int
    body: str | None
    lookups: frozenset[tuple[str, str]]


class _Written(NamedTuple):
    """The numbers of the written rows, and the Command ids of the asked Messages."""

    numbers: dict[_Identity, int]
    committed: dict[str, object]


_PACKED = b"\x01"


def stored_row(kind: str, key: str, body: str) -> tuple[bytes, int]:
    """The body as stored, a packed frame or plain text, and the row's checksum."""

    packed = pack_record_payload(body)
    raw = packed if isinstance(packed, bytes) else packed.encode("utf-8")
    return raw, _checksum(kind, key, body)


def _checksum(kind: str, key: str, body: str) -> int:
    return zlib.crc32(body.encode("utf-8"), zlib.crc32(f"{kind}\0{key}\0".encode()))


def read_stored_row(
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
        raise StoredRowInvalid(
            kind=kind, key=key, reason=str(error), number=number
        ) from error
    return StoredRow(number, kind, key, body)


def lookup_damage_on(connection: sqlite3.Connection) -> str | None:
    """What SQLite finds wrong with the lookups, whose index holds them again."""

    (found,) = connection.execute(
        f"PRAGMA integrity_check({OBJECT_LOOKUP_TABLE})"
    ).fetchone()
    return None if found == "ok" else str(found)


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
        # The store's file, where the caller knows it: a scratch copy names the
        # store it was made of, whose files stay beside that one.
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

    def _read_row(self, kind: str, raw: RawRow) -> StoredRow:
        number, key, body, checksum = raw
        return read_stored_row(number, kind, key, body, checksum, self._database)

    def get(self, kind: str, key: str) -> StoredRow | None:
        raw = self._raw(kind, key)
        return None if raw is None else self._read_row(kind, raw)

    def named(self, kind: str, keys: Sequence[str]) -> Iterable[StoredRow]:
        return (self._read_row(kind, raw) for raw in self._raw_named(kind, keys))

    def select(self, kind: str, page: RowPage) -> Iterable[StoredRow]:
        return (self._read_row(kind, raw) for raw in self._raw_page(kind, page))

    def select_kinds(self, kinds: tuple[str, ...]) -> Iterable[StoredRow]:
        return (self._read_row(kind, raw) for kind, raw in self._raw_kinds(kinds))

    def _raw(self, kind: str, key: str) -> RawRow | None:
        return self._connection.execute(
            "SELECT number, key, body, checksum FROM object WHERE kind = ? AND key = ?",
            (kind, key),
        ).fetchone()

    def _raw_named(self, kind: str, keys: Sequence[str]) -> Sequence[RawRow]:
        return self._connection.execute(_NAMED_SQL, (json.dumps(keys), kind)).fetchall()

    def _raw_page(self, kind: str, page: RowPage) -> Sequence[RawRow]:
        by_lookup = page.lookup is not None
        return self._connection.execute(
            (_LOOKUP_PAGE_SQL if by_lookup else _KIND_PAGE_SQL).format(
                order="DESC" if page.newest_first else "ASC",
                besides=_BESIDES_SQL.format(row="l" if by_lookup else "o")
                * len(page.besides),
            ),
            (
                kind,
                *(page.lookup or ()),
                0 if page.after is None else page.after,
                _MAX_NUMBER if page.before is None else page.before,
                *chain.from_iterable(page.besides),
                -1 if page.limit is None else page.limit,
            ),
        ).fetchall()

    def _raw_kinds(self, kinds: tuple[str, ...]) -> Iterable[tuple[str, RawRow]]:
        if not kinds:
            return ()
        places = ", ".join("?" for _ in kinds)
        return [
            (kind, (number, key, body, checksum))
            for kind, number, key, body, checksum in self._connection.execute(
                _KINDS_SQL.format(places=places), kinds
            )
        ]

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

    def identities(self, kind: str) -> Iterator[str]:
        for (key,) in self._connection.execute(
            "SELECT key FROM object WHERE kind = ?", (kind,)
        ):
            yield key

    def count(self, kind: str, page: RowPage) -> int:
        if page.lookup is None:
            raise ValueError("Only rows found by a lookup are counted")
        found = self._connection.execute(
            _LOOKUP_COUNT_SQL.format(
                besides=_BESIDES_SQL.format(row="l") * len(page.besides)
            ),
            (kind, *page.lookup, page.after or 0, *chain.from_iterable(page.besides)),
        )
        return int(found.fetchone()[0])

    def keys(self, kind: str, lookup: tuple[str, str]) -> Iterator[tuple[int, str]]:
        yield from self._connection.execute(
            _LOOKUP_KEYS_SQL, (kind, *lookup)
        ).fetchall()

    def lookups(self, kind: str, number: int) -> Iterator[tuple[str, str]]:
        yield from self._connection.execute(
            "SELECT name, value FROM object_lookup WHERE number = ? AND kind = ?",
            (number, kind),
        ).fetchall()

    def put(
        self, kind: str, key: str, body: str, lookups: tuple[tuple[str, str], ...]
    ) -> None:
        self._write({(kind, key): _Put(body, frozenset(lookups))})

    def delete(self, kind: str, key: str) -> None:
        self._write({(kind, key): None})

    def _write(
        self,
        writes: Mapping[_Identity, _Put | None],
        *,
        read: Mapping[_Identity, StoredRow | None] = _NOTHING_READ,
        message_ids: Collection[str] = (),
    ) -> _Written:
        """Store each row, or delete it for None, in a fixed number of statements.

        One read answers what the writes depend on: the rows they replace, less
        the bodies already `read`, and which of `message_ids` are committed. A
        row equal to the stored one writes nothing.
        """

        held, committed = self._held(writes, read, message_ids)
        numbers = {identity: found.number for identity, found in held.items()}
        deleted: list[tuple[object, ...]] = []
        changed: list[tuple[object, ...]] = []
        dropped: list[tuple[object, ...]] = []
        added: list[tuple[_Identity, tuple[str, str]]] = []
        for identity, put in writes.items():
            kind, key = identity
            found = held.get(identity)
            if put is None:
                if found is None:
                    raise ValueError(f"No row to delete; kind={kind!r} key={key!r}")
                deleted.append((found.number,))
            elif found is None or found.body != put.body:
                body = stored_body(put.body, database=self._database)
                changed.append((kind, key, *stored_row(kind, key, body), self._changed))
            else:
                continue
            before = _NO_LOOKUPS if found is None else found.lookups
            after = _NO_LOOKUPS if put is None else put.lookups
            dropped += ((kind, *lookup, numbers[identity]) for lookup in before - after)
            added += ((identity, lookup) for lookup in after - before)
        self._run(_DELETE_SQL, deleted)
        self._run(_LOOKUP_DELETE_SQL, dropped)
        for kind, key, number in self._run(_PUT_SQL, changed):
            numbers[kind, key] = number
        self._run(
            _LOOKUP_INSERT_SQL,
            [(id_[0], *lookup, numbers[id_]) for id_, lookup in added],
        )
        return _Written(numbers, committed)

    def _run(
        self, sql: str, rows: Sequence[tuple[object, ...]]
    ) -> list[tuple[str, str, int]]:
        """Run one statement over all these rows; what it returns, if it does."""

        return [
            returned
            for places, values, _count in bound_rows(self._connection, rows)
            for returned in self._connection.execute(sql.format(rows=places), values)
        ]

    def _held(
        self,
        writes: Mapping[_Identity, _Put | None],
        read: Mapping[_Identity, StoredRow | None],
        message_ids: Collection[str],
    ) -> tuple[dict[_Identity, _Held], dict[str, object]]:
        """What the store holds of these rows, and these Messages' Command ids."""

        # A row that is deleted or was read needs its body no second time.
        wanted = [
            (*identity, put is not None and identity not in read)
            for identity, put in writes.items()
        ]
        parts = [
            (_HELD_SQL.format(rows=places), values)
            for places, values, _count in bound_rows(
                self._connection, wanted, besides=1
            )
        ]
        if message_ids:
            question, values = parts.pop() if parts else ("", ())
            union = f"{question} UNION ALL " if question else ""
            parts.append(
                (union + _COMMITTED_SQL, (*values, json.dumps(list(message_ids))))
            )
        held: dict[_Identity, _Held] = {}
        committed: dict[str, object] = {}
        for sql, values in parts:
            for kind, key, number, body, checksum, lookups in self._connection.execute(
                sql, values
            ):
                if kind is None:
                    committed[key] = body
                    continue
                known = read.get((kind, key))
                if known is None and writes[kind, key] is not None:
                    known = read_stored_row(
                        number, kind, key, body, checksum, self._database
                    )
                held[kind, key] = _Held(
                    number,
                    None if known is None else known.body,
                    frozenset((name, value) for name, value in json.loads(lookups)),
                )
        return held, committed


class CommandRows(SQLiteRows):
    """The rows one Command reads and writes, written together.

    What the Command puts and deletes waits here, and it reads its own writes.
    They reach the store before a question that needs the whole kind, and at the
    end through `write`, so their number costs no further statements. A row the
    Command read is not read again: nobody else writes in its transaction.
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        changed: LogPosition,
        *,
        owner_database: Path,
    ) -> None:
        super().__init__(connection, changed, owner_database=owner_database)
        self._waiting: dict[_Identity, _Put | None] = {}
        self._read: dict[_Identity, StoredRow | None] = {}

    def write(self, message_ids: Collection[str] = ()) -> dict[str, object]:
        """Write what waits; the Command id of each of these Messages in the log."""

        waiting, self._waiting = self._waiting, {}
        written = self._write(waiting, read=self._read, message_ids=message_ids)
        for (kind, key), put in waiting.items():
            self._read[kind, key] = (
                None
                if put is None
                else StoredRow(written.numbers[kind, key], kind, key, put.body)
            )
        return written.committed

    def get(self, kind: str, key: str) -> StoredRow | None:
        if (kind, key) not in self._read:
            self._read[kind, key] = super().get(kind, key)
        stored = self._read[kind, key]
        if (kind, key) not in self._waiting:
            return stored
        put = self._waiting[kind, key]
        if put is None:
            return None
        # A new row comes after every stored one; its number is not given yet.
        number = _MAX_NUMBER if stored is None else stored.number
        return StoredRow(number, kind, key, put.body)

    def named(self, kind: str, keys: Sequence[str]) -> tuple[StoredRow, ...]:
        unread = [key for key in keys if (kind, key) not in self._read]
        if unread:
            found = {row.key: row for row in super().named(kind, unread)}
            self._read.update(((kind, key), found.get(key)) for key in unread)
        return tuple(row for key in keys if (row := self.get(kind, key)) is not None)

    def select(self, kind: str, page: RowPage) -> tuple[StoredRow, ...]:
        self._write_kind(kind)
        rows = tuple(super().select(kind, page))
        self._read.update(((kind, row.key), row) for row in rows)
        return rows

    def select_kinds(self, kinds: tuple[str, ...]) -> tuple[StoredRow, ...]:
        if any(waiting in kinds for waiting, _key in self._waiting):
            self.write()
        rows = tuple(super().select_kinds(kinds))
        self._read.update(((row.kind, row.key), row) for row in rows)
        return rows

    def kinds(self) -> Iterator[str]:
        self.write()
        return super().kinds()

    def values(self, kind: str, lookup: str) -> Iterator[str]:
        self._write_kind(kind)
        return super().values(kind, lookup)

    def identities(self, kind: str) -> Iterator[str]:
        self._write_kind(kind)
        return super().identities(kind)

    def count(self, kind: str, page: RowPage) -> int:
        self._write_kind(kind)
        return super().count(kind, page)

    def keys(self, kind: str, lookup: tuple[str, str]) -> Iterator[tuple[int, str]]:
        self._write_kind(kind)
        return super().keys(kind, lookup)

    def lookups(self, kind: str, number: int) -> Iterator[tuple[str, str]]:
        self._write_kind(kind)
        return super().lookups(kind, number)

    def put(
        self, kind: str, key: str, body: str, lookups: tuple[tuple[str, str], ...]
    ) -> None:
        if (kind, key) in self._waiting and self._waiting[kind, key] is None:
            # Put again after its deletion, the row gets a new number.
            self.write()
        self._waiting[kind, key] = _Put(body, frozenset(lookups))

    def delete(self, kind: str, key: str) -> None:
        if (kind, key) in self._waiting:
            self.write()
        try:
            if self.get(kind, key) is None:
                raise ValueError(f"No row to delete; kind={kind!r} key={key!r}")
        except StoredRowInvalid:
            # A damaged row is deleted like any other, and not read again.
            self._read[kind, key] = None
        self._waiting[kind, key] = None

    def _write_kind(self, kind: str) -> None:
        if any(waiting == kind for waiting, _key in self._waiting):
            self.write()


__all__ = [
    "OBJECT_LOOKUP_TABLE",
    "OBJECT_SCHEMA_SQL",
    "OBJECT_TABLE",
    "OBJECT_TABLES",
    "CommandRows",
    "RawRow",
    "SQLiteRows",
    "lookup_damage_on",
    "read_stored_row",
    "stored_row",
]
