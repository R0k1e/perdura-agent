"""Which rows of a store were read, to say that a long history was not."""

import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from weakref import WeakKeyDictionary

import pytest
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.kernel.messaging.rows import RowKind, RowPage, StoredRow
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel


class RowsRead:
    """The numbers of the rows each store gave out, by the name of their kind."""

    def __init__(self) -> None:
        self._read: defaultdict[tuple[Path, str], set[int]] = defaultdict(set)

    def note(self, database: Path, row: StoredRow) -> None:
        self._read[database.resolve(), row.kind].add(row.number)

    def of[RowT: BaseModel](self, database: Path, kind: RowKind[RowT]) -> int:
        """How many different rows of this kind were read of this store."""

        return len(self._read[database.resolve(), kind.name])

    def take(self, database: Path) -> dict[str, int]:
        """How many different rows of each kind were read; counting starts anew."""

        store = database.resolve()
        taken = {
            kind: len(numbers)
            for (path, kind), numbers in self._read.items()
            if path == store and numbers
        }
        for key in [key for key in self._read if key[0] == store]:
            del self._read[key]
        return taken


def record_rows_read(monkeypatch: pytest.MonkeyPatch) -> RowsRead:
    """Watch every store of this process from now on."""

    seen = RowsRead()
    stores: WeakKeyDictionary[SQLiteRows, Path] = WeakKeyDictionary()
    open_rows, get, select = SQLiteRows.__init__, SQLiteRows.get, SQLiteRows.select

    def opened(
        rows: SQLiteRows,
        connection: sqlite3.Connection,
        changed: LogPosition,
        *,
        owner_database: Path | None = None,
    ) -> None:
        open_rows(rows, connection, changed, owner_database=owner_database)
        stores[rows] = next(
            Path(path)
            for _number, name, path in connection.execute("PRAGMA database_list")
            if name == "main"
        )

    def got(rows: SQLiteRows, kind: str, key: str) -> StoredRow | None:
        row = get(rows, kind, key)
        if row is not None:
            seen.note(stores[rows], row)
        return row

    def selected(rows: SQLiteRows, kind: str, page: RowPage) -> Iterator[StoredRow]:
        for row in select(rows, kind, page):
            seen.note(stores[rows], row)
            yield row

    monkeypatch.setattr(SQLiteRows, "__init__", opened)
    monkeypatch.setattr(SQLiteRows, "get", got)
    monkeypatch.setattr(SQLiteRows, "select", selected)
    return seen


__all__ = ["RowsRead", "record_rows_read"]
