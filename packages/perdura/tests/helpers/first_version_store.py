"""Rewrite a stopped Context store as one written before the retired mechanisms.

The running Context writes neither the fields the first Message versions had
nor an event action, so a store is written by it and then given both, in its
log and in its current records. The upgrade reads the result as it reads a
store an earlier release left.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path

from perdura.abi.json import JsonObject
from perdura.abi.notice.message_name import parse_message_name
from perdura.infra.persistence.message_log.partition_rewrite import (
    reseal_partition_root,
)
from perdura.infra.persistence.message_log.payload_bytes import (
    decode_payload_bytes,
    encode_payload_bytes,
)
from perdura.infra.persistence.message_log.record_payload import (
    pack_record_payload,
    unpack_record_payload,
)
from perdura.kernel.context.message_migrations import CONTEXT_MESSAGE_MIGRATIONS
from perdura.primitive.json import canonical_json

from helpers.revision5_partitions import split_context_objects

_SETTLED_SYSCALLS = frozenset(
    {
        "syscall.cancelled",
        "syscall.failed",
        "syscall.outcome_unknown",
        "syscall.succeeded",
        "syscall.timed_out",
    }
)
_EVENT_SUBSCRIPTION = "context.event_subscription"
_SCHEDULE = "context.schedule"
_REWRITTEN_PARTITIONS = (_EVENT_SUBSCRIPTION, "context.run_inbox_frame", _SCHEDULE)


def _with_action(
    subscription: JsonObject, actions: Mapping[str, JsonObject]
) -> JsonObject:
    source = subscription["source"]
    assert isinstance(source, dict)
    return {**subscription, "action": actions[str(source["kind"])]}


def _first_version(
    name: str, payload: JsonObject, actions: Mapping[str, JsonObject]
) -> JsonObject:
    if name == "step.started":
        return {**payload, "wait_resolutions": []}
    if name in _SETTLED_SYSCALLS:
        return {**payload, "spawn_notice": None}
    if name == "event.subscription_registered":
        # A registration from a Step had no CodeRun goal binding.
        subscription = payload["subscription"]
        assert isinstance(subscription, dict)
        return {
            **{
                key: value
                for key, value in payload.items()
                if key != "code_goal_revision"
            },
            "subscription": _with_action(subscription, actions),
        }
    if name == "event.fired":
        source = payload["source"]
        assert isinstance(source, dict)
        return {**payload, "action": actions[str(source["kind"])]}
    return payload


def _first_record(
    partition: str,
    record: JsonObject,
    actions: Mapping[str, JsonObject],
) -> JsonObject:
    if partition == _SCHEDULE:
        # Long due: the Host was stopped past the time.
        return {**record, "due_at": 1.0}
    if partition == _EVENT_SUBSCRIPTION:
        subscription = record["subscription"]
        assert isinstance(subscription, dict)
        return {
            **{
                key: value
                for key, value in record.items()
                if key not in {"hold", "code_goal_revision"}
            },
            "subscription": _with_action(subscription, actions),
            "pending_spawn_fire_id": None,
            "pending_spawn_fired_at": None,
            "active_spawn_operation_id": None,
            "active_spawn_fired_at": None,
            "spawn_failure_streak": 0,
            "spawn_hold": record.get("hold"),
        }
    meta, payload = record["meta"], record["payload"]
    assert isinstance(meta, dict) and isinstance(payload, dict)
    name = str(meta["name"])
    if parse_message_name(name) not in CONTEXT_MESSAGE_MIGRATIONS:
        return record
    return {
        **record,
        "schema_version": 1,
        "payload": _first_version(name, payload, actions),
    }


def remove_work_terminal_projection(connection: sqlite3.Connection) -> None:
    """Stores through revision five lacked terminals and native wait positions.

    They also kept each kind of record in a partition of its own.
    """
    split_context_objects(connection)
    connection.execute("DROP TABLE IF EXISTS work_terminal")
    for partition in ("context.operation", "context.current_operation"):
        for key, payload in connection.execute(
            "SELECT record_key, payload_json FROM actor_state_record WHERE partition = ?",
            (partition,),
        ):
            record = json.loads(unpack_record_payload(payload))
            if "request_position" not in record:
                continue
            del record["request_position"]
            changed = canonical_json(record)
            connection.execute(
                "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
                "WHERE partition = ? AND record_key = ?",
                (
                    pack_record_payload(changed),
                    sha256(changed.encode("utf-8")).hexdigest(),
                    partition,
                    key,
                ),
            )


def remove_pending_event_projection(connection: sqlite3.Connection) -> None:
    """Stores through revision five did not contain outstanding callback records."""
    remove_work_terminal_projection(connection)
    partition = "context.pending_event_firing"
    connection.execute(
        "DELETE FROM actor_state_record WHERE partition = ?", (partition,)
    )
    connection.execute(
        "DELETE FROM actor_state_partition WHERE partition = ?", (partition,)
    )
    reseal_partition_root(connection)


def remove_grounded_write_projection(connection: sqlite3.Connection) -> None:
    """Stores through revision four did not yet contain this derived partition."""
    split_context_objects(connection)
    partition = "context.grounded_write_version"
    connection.execute(
        "DELETE FROM actor_state_record WHERE partition = ?", (partition,)
    )
    connection.execute(
        "DELETE FROM actor_state_partition WHERE partition = ?", (partition,)
    )
    reseal_partition_root(connection)


def write_as_first_version(database: Path, *, actions: Mapping[str, JsonObject]) -> int:
    """Give one Context store its first Message versions; return the rows changed.

    `actions` names the retired action of every subscription by source kind.
    """

    changed = 0
    with sqlite3.connect(database) as connection:
        split_context_objects(connection)
        for seq, name, data in connection.execute(
            "SELECT seq, name, data_json FROM message_log ORDER BY seq"
        ).fetchall():
            if parse_message_name(name) not in CONTEXT_MESSAGE_MIGRATIONS:
                continue
            payload = _first_version(
                name, json.loads(decode_payload_bytes(data)), actions
            )
            connection.execute(
                "UPDATE message_log SET schema_version = 1, data_json = ? "
                "WHERE seq = ?",
                (encode_payload_bytes(canonical_json(payload)), seq),
            )
            changed += 1
        for partition in _REWRITTEN_PARTITIONS:
            for key, data in connection.execute(
                "SELECT record_key, payload_json FROM actor_state_record "
                "WHERE partition = ?",
                (partition,),
            ).fetchall():
                record = json.loads(unpack_record_payload(data))
                text = canonical_json(_first_record(partition, record, actions))
                connection.execute(
                    "UPDATE actor_state_record SET payload_json = ?, "
                    "payload_sha256 = ? WHERE partition = ? AND record_key = ?",
                    (
                        pack_record_payload(text),
                        sha256(text.encode("utf-8")).hexdigest(),
                        partition,
                        key,
                    ),
                )
        remove_pending_event_projection(connection)
        remove_grounded_write_projection(connection)
        connection.execute("PRAGMA user_version = 3")
    return changed


__all__ = [
    "remove_grounded_write_projection",
    "remove_pending_event_projection",
    "remove_work_terminal_projection",
    "write_as_first_version",
]
