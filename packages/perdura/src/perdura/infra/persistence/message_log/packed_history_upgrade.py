"""Revision 2 to 3: current Steps without execution, packed payloads, no free pages.

Three changes bring a Context store to the layout the running Context writes.
A current Step of a Run that is not executing keeps its facts and drops its
execution record, which the Step history already holds. Every record payload
above the packing threshold is stored as a tagged zlib frame; its digest is
the digest of the unpacked canonical text and stays unchanged. The file is then
rebuilt, which returns the pages that earlier releases of its records left
free. The immutable log is never rewritten.
"""

from __future__ import annotations

import json
import sqlite3
from hashlib import sha256

from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.run.models import MUTATING_RUN_PHASES
from perdura.primitive.json import canonical_json

from .generation_upgrade import register_generation_migrator
from .partition_rewrite import delete_partition_records
from .record_payload import pack_record_payload, unpack_record_payload

_CURRENT_STEP = ActorStatePartition.CONTEXT_CURRENT_STEP.value
_CURRENT_OPERATION = ActorStatePartition.CONTEXT_CURRENT_OPERATION.value
_RUN = ActorStatePartition.CONTEXT_RUN.value
_BATCH = 2_000


@register_generation_migrator(from_generation=2, to_generation=3)
def pack_history_and_current_steps(connection: sqlite3.Connection) -> None:
    scope = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if scope is not None and scope[0] == "context":
        executing = _executing_runs(connection)
        _release_settled_executions(connection, executing)
        _release_settled_operations(connection, executing)
    _pack_records(connection)
    connection.execute("PRAGMA user_version = 3")
    connection.commit()
    # A rebuild runs outside any transaction and keeps the user version.
    connection.execute("VACUUM")


def _executing_runs(connection: sqlite3.Connection) -> dict[str, bool]:
    executing = {phase.value for phase in MUTATING_RUN_PHASES}
    return {
        run_id: phase in executing
        for run_id, phase in connection.execute(
            "SELECT json_extract(payload_json, '$.invocation.run_id'), "
            "json_extract(payload_json, '$.phase') "
            "FROM actor_state_record WHERE partition = ?",
            (_RUN,),
        )
    }


def _release_settled_operations(
    connection: sqlite3.Connection, held: dict[str, bool]
) -> None:
    """Drop settled Operations whose Run is not executing from current state."""

    released = [
        key
        for key, stored in connection.execute(
            "SELECT record_key, payload_json FROM actor_state_record "
            "WHERE partition = ?",
            (_CURRENT_OPERATION,),
        )
        if settled_outside_execution(json.loads(unpack_record_payload(stored)), held)
    ]
    delete_partition_records(connection, _CURRENT_OPERATION, released)


def settled_outside_execution(
    operation: dict[str, object], held: dict[str, bool]
) -> bool:
    run_id = operation.get("run_id")
    return (
        operation.get("phase") == "settled"
        and operation.get("outcome") is not None
        and not (isinstance(run_id, str) and held.get(run_id, True))
    )


def _release_settled_executions(
    connection: sqlite3.Connection, held: dict[str, bool]
) -> None:
    updates: list[tuple[object, str, str]] = []
    rows = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record WHERE partition = ?",
        (_CURRENT_STEP,),
    ).fetchall()
    for key, stored in rows:
        step = json.loads(unpack_record_payload(stored))
        if held.get(step["run_id"], True):
            continue
        terminal = step.get("terminal")
        if step.get("execution") is None and (
            terminal is None or terminal.get("execution_result") is None
        ):
            continue
        step["execution"] = None
        if terminal is not None:
            terminal["execution_result"] = None
        payload = canonical_json(step)
        updates.append((payload, sha256(payload.encode("utf-8")).hexdigest(), key))
    connection.executemany(
        "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
        "WHERE partition = ? AND record_key = ?",
        [(payload, digest, _CURRENT_STEP, key) for payload, digest, key in updates],
    )


def _pack_records(connection: sqlite3.Connection) -> None:
    last = 0
    while True:
        batch = connection.execute(
            "SELECT rowid, payload_json FROM actor_state_record "
            "WHERE rowid > ? AND typeof(payload_json) = 'text' ORDER BY rowid LIMIT ?",
            (last, _BATCH),
        ).fetchall()
        if not batch:
            return
        last = batch[-1][0]
        connection.executemany(
            "UPDATE actor_state_record SET payload_json = ? WHERE rowid = ?",
            [
                (value, rowid)
                for rowid, payload in batch
                if isinstance(value := pack_record_payload(payload), bytes)
            ],
        )


__all__ = ["pack_history_and_current_steps"]
