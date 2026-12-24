"""Index committed result bodies as Context values, in the upgrade of a released store.

Before the upgrade the partition held each result body as `{sha256, size}`
keyed by its digest. It becomes the Context value index, whose entries carry
their kind; each stored body is rewritten in place as a result-body entry.
Python values join the index when the Context first opens, since their files
are not part of the upgraded SQLite copy.
"""

from __future__ import annotations

import json
import sqlite3

from perdura.kernel.context.partitions.value import CONTEXT_VALUE
from perdura.kernel.context.value_index import ResultBodyValue, value_record_key
from perdura.kernel.operation.result_storage import HistoryBlob

from ..record_payload import pack_record_payload, unpack_record_payload
from .retired import captured_payload, stored_under


def index_values(connection: sqlite3.Connection) -> None:
    root = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    partition = stored_under(CONTEXT_VALUE)
    stored = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (partition,),
    ).fetchall()
    for key, payload in stored:
        document = json.loads(unpack_record_payload(payload))
        if "kind" in document:
            # Already an index entry: a store that holds the current shape
            # under an older revision number passes through unchanged.
            continue
        entry = ResultBodyValue.of(HistoryBlob.model_validate(document))
        payload_json, payload_sha256 = captured_payload(entry)
        connection.execute(
            "UPDATE actor_state_record SET record_key = ?, payload_json = ?, "
            "payload_sha256 = ? WHERE partition = ? AND record_key = ?",
            (
                str(value_record_key(entry)),
                pack_record_payload(payload_json),
                payload_sha256,
                partition,
                key,
            ),
        )


__all__ = ["index_values"]
