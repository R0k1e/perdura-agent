"""How far a store's retained history is known to pass its checks.

Retained Messages never change, so a store that was checked through a position
is checked again only after it. Two checks are kept: the row invariants of the
log, which no definition decides, and the typed decode under one set of
definitions. Disposable: a missing row or a different digest only makes the
next check read the whole history again. It contributes nothing to history,
receipts or state.
"""

import sqlite3

from perdura.primitive.identities import LogPosition

HISTORY_CHECK_TABLE = "history_check"
HISTORY_CHECK_TABLE_SQL = """
CREATE TABLE history_check (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    rows_through_position INTEGER NOT NULL CHECK (rows_through_position >= 0),
    definitions_sha256 TEXT NOT NULL,
    typed_through_position INTEGER NOT NULL CHECK (typed_through_position >= 0)
)
"""


def _row(connection: sqlite3.Connection) -> tuple[int, str, int] | None:
    present = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?",
        (HISTORY_CHECK_TABLE,),
    ).fetchone()
    if present is None:
        return None
    return connection.execute(
        "SELECT rows_through_position, definitions_sha256, typed_through_position "
        "FROM history_check WHERE singleton = 1"
    ).fetchone()


def rows_checked_through_on(connection: sqlite3.Connection) -> LogPosition:
    """The position the log's row invariants were checked through."""

    row = _row(connection)
    return LogPosition(0) if row is None else LogPosition(row[0])


def typed_checked_through_on(
    connection: sqlite3.Connection, definitions_sha256: str
) -> LogPosition:
    """The position the history decodes through under these definitions."""

    row = _row(connection)
    if row is None or row[1] != definitions_sha256:
        return LogPosition(0)
    return LogPosition(row[2])


def record_rows_checked_on(
    connection: sqlite3.Connection, position: LogPosition
) -> None:
    """Record checked row invariants inside the caller's write transaction."""

    connection.execute(
        """
        INSERT INTO history_check (
            singleton, rows_through_position, definitions_sha256,
            typed_through_position
        )
        VALUES (1, ?, '', 0)
        ON CONFLICT (singleton) DO UPDATE SET
            rows_through_position = excluded.rows_through_position
        """,
        (int(position),),
    )


def record_typed_checked_on(
    connection: sqlite3.Connection,
    definitions_sha256: str,
    position: LogPosition,
) -> None:
    """Record a completed typed check, when this writable store keeps the table."""

    present = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?",
        (HISTORY_CHECK_TABLE,),
    ).fetchone()
    if present is None or connection.execute("PRAGMA query_only").fetchone()[0]:
        return
    with connection:
        connection.execute(
            """
            INSERT INTO history_check (
                singleton, rows_through_position, definitions_sha256,
                typed_through_position
            )
            VALUES (1, 0, ?, ?)
            ON CONFLICT (singleton) DO UPDATE SET
                definitions_sha256 = excluded.definitions_sha256,
                typed_through_position = excluded.typed_through_position
            """,
            (definitions_sha256, int(position)),
        )


__all__ = [
    "HISTORY_CHECK_TABLE",
    "HISTORY_CHECK_TABLE_SQL",
    "record_rows_checked_on",
    "record_typed_checked_on",
    "rows_checked_through_on",
    "typed_checked_through_on",
]
