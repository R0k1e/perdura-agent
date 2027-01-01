"""Read another store while one store upgrades.

The upgrade of one store takes what others hold, and those can be damaged.
Damage lasts: the reader logs it and the upgrade goes on without that store,
which stays as it is until its own upgrade refuses it. A disk read error can
pass or last, so the store is read again a few times shortly; one that stays is
damage, because a bad sector would otherwise keep the whole Host closed. Any
other failure, such as a store that is locked or a process with too many open
files, may be gone at the next start: it stops this upgrade, which then runs
again and loses nothing.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from enum import Enum, auto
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
# How long to wait before each further read of a store the disk did not give.
_READ_AGAIN_AFTER_SECONDS = (0.1, 0.3, 0.6)


class _Failure(Enum):
    """What kept a store from being read."""

    DAMAGE = auto()
    DISK_READ = auto()
    PASSING = auto()


def read_other_store[T](
    store: Path,
    read: Callable[[sqlite3.Connection], T],
    *,
    damaged: Callable[[], T],
    without: str,
) -> T:
    """What `read` finds in the store, or `damaged()` when it cannot be read.

    `read` runs again after a disk read error. `without` says in the log what
    the upgrade then goes on without.
    """

    waits = iter(_READ_AGAIN_AFTER_SECONDS)
    while True:
        try:
            with closing(sqlite3.connect(_uri(store.resolve()), uri=True)) as opened:
                return read(opened)
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
            failure = _failure(store, error)
            if failure is _Failure.PASSING:
                logger.error(
                    "released_upgrade: another store could not be read now, so this "
                    "upgrade stops and runs again at the next start; store={!r} "
                    "error={}: {}",
                    str(store),
                    type(error).__name__,
                    error,
                )
                raise
            wait = next(waits, None) if failure is _Failure.DISK_READ else None
            if wait is None:
                logger.warning(
                    "released_upgrade: another store is damaged and the upgrade goes "
                    "on without {}; store={!r} error={}: {}",
                    without,
                    str(store),
                    type(error).__name__,
                    error,
                )
                return damaged()
        time.sleep(wait)


def _uri(store: Path) -> str:
    """How SQLite reads the store, also in a folder it may not write.

    It writes files beside a store in WAL mode even to read it. A store whose
    Host stopped normally has no log left, so the file alone is whole.
    """

    alone = not os.access(store.parent, os.W_OK) and not Path(f"{store}-wal").exists()
    return f"{readonly_uri(store)}{'&immutable=1' if alone else ''}"


def _failure(store: Path, error: Exception) -> _Failure:
    if isinstance(error, sqlite3.Error):
        extended = getattr(error, "sqlite_errorcode", None)
        code = None if extended is None else extended & _PRIMARY_CODE
        if code is None or code in _DAMAGED_CODES:
            return _Failure.DAMAGE
        if code not in {sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR}:
            return _Failure.PASSING
        # SQLite does not say what the system refused; opening the file does.
        try:
            with store.open("rb"):
                return (
                    _Failure.DISK_READ
                    if code == sqlite3.SQLITE_IOERR
                    else _Failure.PASSING
                )
        except OSError as refused:
            return _system_failure(refused)
    return _system_failure(error) if isinstance(error, OSError) else _Failure.DAMAGE


def _system_failure(error: OSError) -> _Failure:
    if isinstance(error, PermissionError):
        return _Failure.DAMAGE
    return _Failure.DISK_READ if error.errno == errno.EIO else _Failure.PASSING


__all__ = ["read_other_store"]
