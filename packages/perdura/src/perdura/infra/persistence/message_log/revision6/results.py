"""Move result versions and publications under their WorkItems."""

from __future__ import annotations

import sqlite3


def move_results(connection: sqlite3.Connection) -> None:
    """Reserved in the revision 6 order; changes nothing yet."""


__all__ = ["move_results"]
