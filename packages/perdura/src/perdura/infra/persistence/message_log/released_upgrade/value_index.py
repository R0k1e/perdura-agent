"""Index committed result bodies as Context values, in the upgrade of a released store.

A release held each result body as `{sha256, size}` keyed by its digest. It
becomes an entry of the Context value index, whose entries carry their kind.
Python values join the index when the Context first opens, since their files
are not part of the upgraded SQLite copy.
"""

from __future__ import annotations

import sqlite3

from .stored_records import (
    record_key,
    released_owner,
    released_records,
    rewrite_record,
)

_RESULT_BODIES = "context.history_blob"
_KIND = "result_body"


def index_values(connection: sqlite3.Connection) -> None:
    owner = released_owner(connection)
    if owner is None or owner.scope != "context":
        return
    for record in tuple(released_records(connection, _RESULT_BODIES)):
        body = record.fields
        if "kind" in body:
            # Already an index entry: a store that holds the current shape
            # under an older revision number passes through unchanged.
            continue
        digest = body["sha256"]
        rewrite_record(
            connection,
            _RESULT_BODIES,
            record.key,
            {"kind": _KIND, "digest": digest, "size": body["size"]},
            new_key=record_key(_KIND, str(digest)),
        )


__all__ = ["index_values"]
