"""Close the revision 6 step on the upgraded copy."""

from __future__ import annotations

import sqlite3


def seal_revision6(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA user_version = 6")


__all__ = ["seal_revision6"]
