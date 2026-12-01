"""Open a SQLite store for a test's direct reads and writes, and close it on exit.

`with sqlite3.connect(path) as connection:` only commits or rolls back; it does
not close. The connection then outlives the block until the cyclic garbage
collector finalizes it, and closing a WAL-mode store checkpoints its `-wal`
into the database file at whatever moment that collection lands -- possibly
inside the operation under test, which then appears to have written a store it
only read.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from os import PathLike


@contextmanager
def sqlite_transaction(database: str | PathLike[str]) -> Iterator[sqlite3.Connection]:
    """A connection whose block commits (or rolls back) and which is closed on exit."""

    with closing(sqlite3.connect(database)) as connection, connection:
        yield connection
