"""Move retired Run and Step records into the legacy execution partition."""

from __future__ import annotations

import sqlite3


def move_legacy_execution(connection: sqlite3.Connection) -> None:
    """Reserved in the revision 6 order; changes nothing yet."""


__all__ = ["move_legacy_execution"]
