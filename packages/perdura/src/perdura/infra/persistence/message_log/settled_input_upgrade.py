"""Keep only the first delivery of an unread Message after a Run ended."""

from __future__ import annotations

import json
import sqlite3

from perdura.kernel.legacy.stored_execution import (
    STORED_PENDING_DELIVERY_PHASE,
    STORED_SETTLED_RUN_PHASES,
)

from .released_upgrade.stored_records import delete_records
from .retired_partitions import RetiredPartition

_DELIVERY = RetiredPartition.RUN_INBOX_DELIVERY.value
_RUN = RetiredPartition.RUN.value
_STEP = RetiredPartition.STEP.value
_INPUT = RetiredPartition.CONVERSATION_INPUT.value


def release_settled_inputs(connection: sqlite3.Connection) -> None:
    scope = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if scope is not None and scope[0] == "context":
        _release_ended_run_carries(connection)


def _release_ended_run_carries(connection: sqlite3.Connection) -> None:
    settled_runs = {
        run_id
        for run_id, phase in connection.execute(
            "SELECT json_extract(payload_json, '$.invocation.run_id'), "
            "json_extract(payload_json, '$.phase') "
            "FROM actor_state_record WHERE partition = ?",
            (_RUN,),
        )
        if phase in STORED_SETTLED_RUN_PHASES
    }
    channel_inputs = {
        message_id
        for (message_id,) in connection.execute(
            "SELECT json_extract(payload_json, '$.message_id') "
            "FROM actor_state_record WHERE partition = ? "
            "AND json_extract(payload_json, '$.channel_id') IS NOT NULL",
            (_INPUT,),
        )
    }
    listed: set[tuple[str, str]] = set()
    for run_id, message_ids in connection.execute(
        "SELECT json_extract(payload_json, '$.run_id'), "
        "json_extract(payload_json, '$.inbox_message_ids') "
        "FROM actor_state_record WHERE partition = ?",
        (_STEP,),
    ):
        listed.update((run_id, message_id) for message_id in json.loads(message_ids))
    seen: set[str] = set()
    kept: list[str] = []
    released: list[str] = []
    rows = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (_DELIVERY,),
    ).fetchall()
    for key, payload_json in rows:
        delivery = json.loads(payload_json)
        message_id = delivery["message_id"]
        run_id = delivery["run_id"]
        first = message_id not in seen
        seen.add(message_id)
        if (
            not first
            and delivery.get("phase", STORED_PENDING_DELIVERY_PHASE)
            == STORED_PENDING_DELIVERY_PHASE
            and run_id in settled_runs
            and message_id not in channel_inputs
            and (run_id, message_id) not in listed
        ):
            released.append(key)
        else:
            kept.append(key)
    delete_records(connection, _DELIVERY, released)


__all__ = ["release_settled_inputs"]
