"""Typed SQLite operation and shielded transaction cleanup boundaries."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import aiosqlite
import anyio
from perdura.kernel.messaging.message_log import MessageLogOperationFailed


@contextmanager
def translate_sqlite_errors(
    *,
    location: str,
    path: Path,
) -> Iterator[None]:
    """Map driver failures while preserving domain errors and cancellation."""

    try:
        yield
    except sqlite3.DatabaseError as error:
        raise MessageLogOperationFailed(
            location=location,
            path=path,
            reason=f"{type(error).__name__}: {error}",
        ) from error


async def run_on_connection_thread[T](
    connection: aiosqlite.Connection,
    work: Callable[[sqlite3.Connection], T],
) -> T:
    """Run one synchronous unit of work on the connection's own thread, once.

    aiosqlite owns one worker thread per connection, and every one of its
    calls -- each `execute`, cursor fetch, cursor close, `commit`, and
    `rollback` -- is a separate submission to that thread the event loop then
    waits for. Under GIL contention each submission costs about one switch
    interval, so a unit of work that issues many statements pays that cost
    once per statement. This queues `work` as one submission instead; it
    receives the connection's `sqlite3.Connection` on that thread, which
    stays the only thread that touches it.

    aiosqlite has no public entry for queueing a function: `_execute` is the
    one method all of its public calls go through, so this is the same
    submission they make, one per call instead of one per statement.

    The worker keeps its last result until its next submission. The result
    therefore travels in a box this coroutine empties, so a large value the
    caller drops is released by the caller and never by the next submission.
    """

    box: list[T] = []

    def bound() -> None:
        box.append(work(connection._conn))

    await connection._execute(bound)
    return box.pop()


async def shielded_rollback_after_failure(
    connection: aiosqlite.Connection,
    failure: BaseException,
) -> None:
    """Rollback without replacing cancellation with a cleanup failure."""

    try:
        with anyio.CancelScope(shield=True):
            await connection.rollback()
    except sqlite3.DatabaseError as cleanup_error:
        if isinstance(failure, anyio.get_cancelled_exc_class()):
            failure.add_note(
                "SQLite rollback also failed during cancellation; "
                f"cleanup_error={type(cleanup_error).__name__}: {cleanup_error}"
            )
            return
        raise


async def shielded_close_after_failure(
    connection: aiosqlite.Connection,
    failure: BaseException,
) -> None:
    """Close a partially opened connection without masking its primary failure."""

    try:
        with anyio.CancelScope(shield=True):
            await connection.close()
    except sqlite3.DatabaseError as cleanup_error:
        failure.add_note(
            "SQLite close also failed during open cleanup; "
            f"cleanup_error={type(cleanup_error).__name__}: {cleanup_error}"
        )


__all__ = []
