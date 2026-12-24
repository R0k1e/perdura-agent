"""Store each WorkItem a released build left created as an active one.

A released build stored a created WorkItem as "ready"; the current build
starts a WorkItem when it is created, so such an item is active.
"""

from __future__ import annotations

import sqlite3

from .stored_records import released_owner, released_records, rewrite_record

_WORK_ITEMS = "context.work_item"
_CREATED = "ready"


def activate_created_work_items(connection: sqlite3.Connection) -> None:
    owner = released_owner(connection)
    if owner is None or owner.scope != "context":
        return
    for record in tuple(released_records(connection, _WORK_ITEMS)):
        fields = record.fields
        if fields.get("phase") == _CREATED:
            rewrite_record(
                connection, _WORK_ITEMS, record.key, {**fields, "phase": "active"}
            )


__all__ = ["activate_created_work_items"]
