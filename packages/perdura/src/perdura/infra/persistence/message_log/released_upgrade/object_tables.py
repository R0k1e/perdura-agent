"""Create the tables that hold every object as one row."""

from __future__ import annotations

import sqlite3

from ..object_rows import OBJECT_SCHEMA_SQL


def create_object_tables(connection: sqlite3.Connection) -> None:
    for statement in OBJECT_SCHEMA_SQL.values():
        connection.execute(statement)


__all__ = ["create_object_tables"]
