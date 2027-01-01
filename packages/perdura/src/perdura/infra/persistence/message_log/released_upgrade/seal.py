"""Close the upgrade of a released store on the upgraded copy."""

from __future__ import annotations

import sqlite3

from ..format_identity import PERSISTENCE_FORMAT_REVISION


def seal_released_upgrade(connection: sqlite3.Connection) -> None:
    """State the current revision, then compact the copy.

    The dropped tables leave their pages free; a VACUUM returns them, so the
    upgraded store is no larger than its source.
    """

    connection.execute(f"PRAGMA user_version = {PERSISTENCE_FORMAT_REVISION}")
    connection.commit()
    connection.execute("VACUUM")


__all__ = ["seal_released_upgrade"]
