"""Let a test process exit when a test left a store connection open.

Every `aiosqlite` connection runs its SQLite calls on one worker thread that is
not a daemon and ends only when the connection is closed. A test that fails
between opening a store and closing it leaves that thread waiting for work, and
the interpreter joins every such thread before it exits: the run has printed
its failure and then never ends.

A test still owns closing what it opens. This is the one place that ends
whatever a run left open, and it is called once, by the root conftest, after
the last fixture of the session has been torn down -- when no owner remains
that could still use a connection.
"""

from __future__ import annotations

import gc

import aiosqlite


def release_store_connections_left_open() -> int:
    """Stop every connection still open in this process and return how many.

    `Connection.stop` asks the worker thread to close the SQLite connection
    and end; it needs no running event loop, which is gone by the time a
    session finishes.
    """

    released = 0
    for candidate in gc.get_objects():
        if not isinstance(candidate, aiosqlite.Connection):
            continue
        # The same test `aiosqlite.Connection.__del__` applies before it warns
        # that a connection was dropped unclosed. The attribute is read
        # directly so that a release of aiosqlite that renames it fails this
        # module's own test instead of reporting nothing.
        if candidate._connection is None:
            continue
        candidate.stop()
        released += 1
    return released
