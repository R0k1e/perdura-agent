"""Index committed result bodies as Context values."""

from __future__ import annotations

import sqlite3


def index_values(connection: sqlite3.Connection) -> None:
    """Reserved in the revision 6 order; changes nothing yet."""


__all__ = ["index_values"]
