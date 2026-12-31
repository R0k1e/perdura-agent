"""The rows of one read-only snapshot, each read from the store once."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Final

from perdura.infra.persistence.message_log.object_rows import RawRow, SQLiteRows
from perdura.kernel.messaging.rows import CONTEXT_ROW_KIND, RowPage, RowSet, StoredRow
from perdura.primitive.identities import LogPosition

# CROSS JOIN fixes the order: what is wanted bounds what is read.
_NAMED_SQL: Final[str] = """
SELECT o.kind, o.number, o.key, o.body, o.checksum
FROM json_each(?) AS w CROSS JOIN object AS o
ON o.kind = w.value ->> 0 AND o.key = w.value ->> 1
"""
_FOUND_SQL: Final[str] = """
SELECT l.kind, l.name, l.value, o.number, o.key, {body}
FROM json_each(?) AS w CROSS JOIN object_lookup AS l
ON l.kind = w.value ->> 0 AND l.name = w.value ->> 1 AND l.value = w.value ->> 2
CROSS JOIN object AS o ON o.number = l.number
ORDER BY l.number
"""
_FOUND_ROWS_SQL: Final[str] = _FOUND_SQL.format(body="o.body, o.checksum")
_FOUND_KEYS_SQL: Final[str] = _FOUND_SQL.format(body="NULL, 0")

type _Lookup = tuple[str, tuple[str, str]]


class SnapshotRows(SQLiteRows):
    """What was read stays as it is until the snapshot ends.

    So a question may ask for a row as often as it names it, and may say ahead
    what it will ask for. Steps through a long list are not remembered.
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        changed: LogPosition,
        *,
        owner_database: Path,
        context_row: RawRow,
    ) -> None:
        super().__init__(connection, changed, owner_database=owner_database)
        self._read: dict[int, StoredRow] = {}
        self._by_name: dict[tuple[str, str], RawRow | None] = {}
        self._pages: dict[tuple[str, RowPage], Sequence[RawRow]] = {}
        self._found_keys: dict[_Lookup, Sequence[tuple[int, str]]] = {}
        self._hold(CONTEXT_ROW_KIND, RowPage(), (context_row,))

    def read_ahead(self, wanted: RowSet) -> None:
        """Read these rows, with one statement for each way to find them."""

        self._raw_kinds(tuple(kind.name for kind in wanted.kinds))
        self._read_named(tuple((kind.name, key) for kind, key in wanted.rows))
        lookups = {
            (kind.name, (name, value)): RowPage(lookup=(name, value))
            for kind, name, value in wanted.lookups
        }
        rows = self._found(
            _FOUND_ROWS_SQL,
            [
                found
                for found, page in lookups.items()
                if (found[0], page) not in self._pages
            ],
        )
        for found, held in rows.items():
            self._hold(found[0], lookups[found], held)
        keys = {(kind.name, (name, value)) for kind, name, value in wanted.keys}
        for found, held in self._found(
            _FOUND_KEYS_SQL, [found for found in keys if found not in self._found_keys]
        ).items():
            self._found_keys[found] = [(number, key) for number, key, *_ in held]

    def keys(self, kind: str, lookup: tuple[str, str]) -> Iterator[tuple[int, str]]:
        found = self._found_keys.get((kind, lookup))
        return super().keys(kind, lookup) if found is None else iter(found)

    def count(self, kind: str, page: RowPage) -> int:
        rows = self._pages.get((kind, page))
        return super().count(kind, page) if rows is None else len(rows)

    def _read_row(self, kind: str, raw: RawRow) -> StoredRow:
        number, key, *_ = raw
        if self._by_name.get((kind, key)) is not raw:
            return super()._read_row(kind, raw)
        if number not in self._read:
            self._read[number] = super()._read_row(kind, raw)
        return self._read[number]

    def _raw(self, kind: str, key: str) -> RawRow | None:
        if (kind, key) not in self._by_name:
            self._by_name[kind, key] = super()._raw(kind, key)
        return self._by_name[kind, key]

    def _raw_named(self, kind: str, keys: Sequence[str]) -> Sequence[RawRow]:
        self._read_named(tuple((kind, key) for key in keys))
        return [row for key in keys if (row := self._by_name[kind, key]) is not None]

    def _raw_page(self, kind: str, page: RowPage) -> Sequence[RawRow]:
        rows = self._pages.get((kind, page))
        if rows is not None:
            return rows
        whole = self._pages.get((kind, RowPage(page.lookup, besides=page.besides)))
        if whole is not None:
            within = [
                row
                for row in (reversed(whole) if page.newest_first else whole)
                if (page.after is None or row[0] > page.after)
                and (page.before is None or row[0] < page.before)
            ]
            return within[: page.limit]
        rows = super()._raw_page(kind, page)
        if page.after is None and page.before is None:
            return self._hold(kind, page, rows)
        return self._reuse(kind, rows)

    def _raw_kinds(self, kinds: tuple[str, ...]) -> Iterable[tuple[str, RawRow]]:
        unread = tuple(kind for kind in kinds if (kind, RowPage()) not in self._pages)
        by_kind: dict[str, list[RawRow]] = {kind: [] for kind in unread}
        for kind, raw in super()._raw_kinds(unread):
            by_kind[kind].append(raw)
        for kind, rows in by_kind.items():
            self._hold(kind, RowPage(), sorted(rows, key=lambda row: row[0]))
        return [(kind, raw) for kind in kinds for raw in self._pages[kind, RowPage()]]

    def _read_named(self, names: Sequence[tuple[str, str]]) -> None:
        unread = [name for name in names if name not in self._by_name]
        if not unread:
            return
        self._by_name.update(dict.fromkeys(unread))
        for kind, number, key, body, checksum in self._connection.execute(
            _NAMED_SQL, (json.dumps(unread),)
        ):
            self._by_name[kind, key] = (number, key, body, checksum)

    def _found(
        self, sql: str, wanted: Sequence[_Lookup]
    ) -> dict[_Lookup, list[RawRow]]:
        """The rows of each of these lookups, in the order they were first put."""

        found: dict[_Lookup, list[RawRow]] = {lookup: [] for lookup in wanted}
        if found:
            asked = json.dumps([(kind, *lookup) for kind, lookup in found])
            for kind, name, value, *raw in self._connection.execute(sql, (asked,)):
                number, key, body, checksum = raw
                found[kind, (name, value)].append((number, key, body, checksum))
        return found

    def _reuse(self, kind: str, rows: Sequence[RawRow]) -> list[RawRow]:
        """Reuse named rows without retaining the rest of a scan."""
        return [self._by_name.get((kind, row[1])) or row for row in rows]

    def _hold(
        self, kind: str, page: RowPage, rows: Sequence[RawRow]
    ) -> Sequence[RawRow]:
        held = self._reuse(kind, rows)
        self._pages[kind, page] = held
        self._by_name.update(((kind, row[1]), row) for row in held)
        return held


__all__ = ["SnapshotRows"]
