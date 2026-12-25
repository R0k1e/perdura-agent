"""Read another store while one store upgrades.

The upgrade of one store takes what others hold, and those can be damaged.
Damage lasts: the reader logs it and the upgrade goes on without that store,
which stays as it is until its own upgrade refuses it. Any other failure, such
as a store that is locked or a process with too many open files, may be gone at
the next start: it stops this upgrade, which then runs again and loses nothing.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from loguru import logger

from ..schema import readonly_uri

# The file is no store, lacks what a store has, or has a log left in a folder
# this process may not write, without which SQLite does not read it.
_DAMAGED_CODES = frozenset(
    {
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
        sqlite3.SQLITE_ERROR,
        sqlite3.SQLITE_READONLY,
    }
)
_PRIMARY_CODE = 0xFF


def read_other_store[T](
    store: Path,
    read: Callable[[sqlite3.Connection], T],
    *,
    damaged: Callable[[], T],
    without: str,
) -> T:
    """What `read` finds in the store, or `damaged()` when it cannot be read.

    `without` says in the log what the upgrade then goes on without.
    """

    try:
        with closing(sqlite3.connect(_uri(store.resolve()), uri=True)) as connection:
            return read(connection)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
        if not _lasts(store, error):
            logger.error(
                "released_upgrade: another store could not be read now, so this "
                "upgrade stops and runs again at the next start; store={!r} "
                "error={}: {}",
                str(store),
                type(error).__name__,
                error,
            )
            raise
        logger.warning(
            "released_upgrade: another store is damaged and the upgrade goes on "
            "without {}; store={!r} error={}: {}",
            without,
            str(store),
            type(error).__name__,
            error,
        )
        return damaged()


def _uri(store: Path) -> str:
    """How SQLite reads the store, also in a folder it may not write.

    It writes files beside a store in WAL mode even to read it. A store whose
    Host stopped normally has no log left, so the file alone is whole.
    """

    alone = not os.access(store.parent, os.W_OK) and not Path(f"{store}-wal").exists()
    return f"{readonly_uri(store)}{'&immutable=1' if alone else ''}"


def _lasts(store: Path, error: Exception) -> bool:
    """Whether the store reads no better at the next start as it is."""

    if isinstance(error, sqlite3.Error):
        code = getattr(error, "sqlite_errorcode", None)
        if code is None or code & _PRIMARY_CODE in _DAMAGED_CODES:
            return True
        if code & _PRIMARY_CODE != sqlite3.SQLITE_CANTOPEN:
            return False
        # SQLite does not say why it cannot open a file; opening it does.
        try:
            with store.open("rb"):
                return False
        except OSError as refused:
            return isinstance(refused, PermissionError)
    return not isinstance(error, OSError) or isinstance(error, PermissionError)


__all__ = ["read_other_store"]
