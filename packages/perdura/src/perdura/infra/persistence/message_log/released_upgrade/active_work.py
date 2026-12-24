"""Store each WorkItem a released build left created as an active one.

A released build stored a created WorkItem as "ready"; the current build
starts a WorkItem when it is created, so such an item is active. The payload
is rewritten in the partition the released build kept WorkItems in, before
the object merge moves it.
"""

from __future__ import annotations

import json
import sqlite3

from perdura.kernel.context.partitions.work import CONTEXT_WORK_ITEM
from perdura.kernel.context.work.records import WorkItemRecord

from ..record_payload import pack_record_payload, unpack_record_payload
from .retired import captured_payload, stored_under

_CREATED = "ready"


def activate_created_work_items(connection: sqlite3.Connection) -> None:
    partition = stored_under(CONTEXT_WORK_ITEM)
    rows = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record WHERE partition = ?",
        (partition,),
    ).fetchall()
    for key, stored in rows:
        payload = json.loads(unpack_record_payload(stored))
        if payload.get("phase") != _CREATED:
            continue
        text, digest = captured_payload(
            WorkItemRecord.model_validate({**payload, "phase": "active"})
        )
        connection.execute(
            "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
            "WHERE partition = ? AND record_key = ?",
            (pack_record_payload(text), digest, partition, key),
        )


__all__ = ["activate_created_work_items"]
