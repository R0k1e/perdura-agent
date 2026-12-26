"""A store that lost a lookup, as a damaged page leaves it."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

_INDEX = "idx_object_lookup_number"


def lose_a_lookup(store: Path) -> None:
    """Take one lookup from the table and leave it in the index by row.

    SQLite keeps the two alike, so the index is out of its sight meanwhile. The
    store stays as a killed Host leaves it, with its write-ahead log.
    """

    log = store.with_name(f"{store.name}-wal")
    with closing(sqlite3.connect(store)) as connection:
        connection.execute("PRAGMA writable_schema = ON")
        ((row,),) = [
            (found,)
            for found in connection.execute(
                "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_schema "
                "WHERE name = ?",
                (_INDEX,),
            )
        ]
        connection.execute("DELETE FROM sqlite_schema WHERE name = ?", (_INDEX,))
        connection.commit()
        with closing(sqlite3.connect(store)) as blind:
            blind.execute(
                "DELETE FROM object_lookup WHERE (kind, name, value, number) IN "
                "(SELECT kind, name, value, number FROM object_lookup LIMIT 1)"
            )
            blind.commit()
        connection.execute("INSERT INTO sqlite_schema VALUES (?, ?, ?, ?, ?)", row)
        connection.commit()
        left = {path: path.read_bytes() for path in (store, log)}
    for path, content in left.items():
        path.write_bytes(content)


__all__ = ["lose_a_lookup"]
