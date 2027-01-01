"""Tell a store that was refused for now apart from a damaged one.

A store that cannot be opened because the process has no descriptor left, or
the disk no space, is intact: the same opening succeeds once the resource is
back. Whoever would otherwise stop for the Host's lifetime asks here first.
"""

from __future__ import annotations

import errno
import os
import sqlite3
from contextlib import ExitStack
from pathlib import Path

from perdura.abi.observability import ContextOwnerFailure
from perdura.app.context_actor_access import ContextRuntimeUnavailableError

# How long after such a failure the same work is tried again. It stays the same
# however often it fails: the resource can return at any moment.
TRY_AGAIN_SECONDS = 5.0

_ERRNO_FAILURES = {
    errno.EMFILE: ContextOwnerFailure.OPEN_FILES_EXHAUSTED,
    errno.ENFILE: ContextOwnerFailure.OPEN_FILES_EXHAUSTED,
    errno.ENOMEM: ContextOwnerFailure.MEMORY_EXHAUSTED,
    errno.ENOSPC: ContextOwnerFailure.DISK_FULL,
    errno.EDQUOT: ContextOwnerFailure.DISK_FULL,
}
_SQLITE_FAILURES = {
    sqlite3.SQLITE_NOMEM: ContextOwnerFailure.MEMORY_EXHAUSTED,
    sqlite3.SQLITE_IOERR_NOMEM: ContextOwnerFailure.MEMORY_EXHAUSTED,
    sqlite3.SQLITE_FULL: ContextOwnerFailure.DISK_FULL,
    # The shared-memory file beside a store could not grow.
    sqlite3.SQLITE_IOERR_SHMSIZE: ContextOwnerFailure.DISK_FULL,
}
_SQLITE_DAMAGE = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})
# Refusals that say nothing about what the store holds.
_SQLITE_UNEXPLAINED = frozenset(
    {
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_PERM,
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_PROTOCOL,
    }
)
_PRIMARY_CODE = 0xFF


def failure_to_try_again(error: BaseException) -> ContextOwnerFailure | None:
    """The kind of `error` when the same work can succeed later, else None.

    A refusal that already states its kind is believed. Otherwise the failure
    nearest the root decides, so an exhausted resource met while cleaning up
    after damage does not hide the damage.
    """

    chain = _failures(error)
    for item in chain:
        if isinstance(item, ContextRuntimeUnavailableError) and item.cause is not None:
            stated = item.failure
            return stated if stated is not None and stated.is_tried_again else None
    for item in reversed(chain):
        if isinstance(item, MemoryError):
            return ContextOwnerFailure.MEMORY_EXHAUSTED
        if isinstance(item, OSError) and item.errno is not None:
            failure = _ERRNO_FAILURES.get(item.errno)
            if failure is not None:
                return failure
        code = _sqlite_code(item)
        if code is None:
            continue
        if code & _PRIMARY_CODE in _SQLITE_DAMAGE:
            return None
        failure = _SQLITE_FAILURES.get(code) or _SQLITE_FAILURES.get(
            code & _PRIMARY_CODE
        )
        if failure is not None:
            return failure
    return None


def refused_store_failure(
    error: BaseException, store: Path
) -> ContextOwnerFailure | None:
    """`failure_to_try_again` for a store that was to be opened or read.

    A store that is there, and that SQLite refused without calling it damaged,
    is tried again as well: nothing shows that it holds anything wrong.
    """

    failure = failure_to_try_again(error)
    if failure is not None:
        return failure
    codes = {
        code & _PRIMARY_CODE
        for item in _failures(error)
        if (code := _sqlite_code(item)) is not None
    }
    if codes & _SQLITE_UNEXPLAINED and not codes & _SQLITE_DAMAGE and store.exists():
        return ContextOwnerFailure.STORE_NOT_OPENED
    return None


# A store in write-ahead mode is three files; SQLite may open their directory.
_STORE_DESCRIPTORS = 4


def require_free_descriptors() -> None:
    """Let the system refuse a store's opening for a full descriptor table.

    SQLite would refuse it without that reason, and the table may have room
    again before anyone could look.
    """

    with ExitStack() as held:
        for _ in range(_STORE_DESCRIPTORS):
            held.enter_context(open(os.devnull, "rb"))


def _sqlite_code(error: BaseException) -> int | None:
    if not isinstance(error, sqlite3.Error):
        return None
    return getattr(error, "sqlite_errorcode", None)


def _failures(error: BaseException) -> list[BaseException]:
    """`error` and everything it was raised from, outermost first."""

    found: list[BaseException] = []
    waiting: list[BaseException] = [error]
    while waiting:
        item = waiting.pop(0)
        if any(item is known for known in found):
            continue
        found.append(item)
        if isinstance(item, BaseExceptionGroup):
            waiting.extend(item.exceptions)
        origin = item.__cause__
        if origin is None and not item.__suppress_context__:
            origin = item.__context__
        if origin is not None:
            waiting.append(origin)
    return found


__all__ = [
    "TRY_AGAIN_SECONDS",
    "failure_to_try_again",
    "refused_store_failure",
    "require_free_descriptors",
]
