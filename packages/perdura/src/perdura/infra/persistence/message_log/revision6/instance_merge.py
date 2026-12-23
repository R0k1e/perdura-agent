"""Merge the Instance partitions into one partition per object."""

from __future__ import annotations

import sqlite3


def merge_instance_objects(connection: sqlite3.Connection) -> None:
    """Reserved in the revision 6 order; changes nothing yet."""


__all__ = ["merge_instance_objects"]
