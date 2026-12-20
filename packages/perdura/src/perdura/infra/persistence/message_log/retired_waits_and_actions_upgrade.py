"""Revision 3 to 4: retire WorkItem waits, timed suspends and old event actions.

A store written before this revision can hold records of mechanisms that no
longer exist. This step rewrites them to the shapes the running Context writes
now, or removes them where nothing replaces them:

- the admission-wait log index is dropped;
- a WorkItem's registered wait, a Run wait's timeout and a Step failure's
  wait-boundary refusal are removed;
- work and suspend deadline schedules, and the Operations an event `spawn`
  action started, are removed;
- an Agent's event subscription with a `msg` action gets a function that
  raises `NeedsDecision` with the text, so each firing still hands the model
  the text and the event; the Runtime's own instruction watches lose their
  action and wake the model with the event;
- a live subscription with a `spawn` or `code` action has no current form. It
  is cancelled with its pending timer, and its action becomes a function that
  prints the original, from which the running Context tells the Agent once;
- an inbox frame's payload takes the current shape of its Message. A frame
  about a retired wait is removed with its deliveries, and the settlement of
  an event `spawn` command is no longer a conversation input.

Record payloads are read unpacked and written back packed as revision 3
stores them, with the digest of the unpacked canonical text. The log is
untouched.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from functools import partial
from hashlib import sha256

from perdura.abi.json import JsonObject
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.events.registration import CANCELLED_COMMAND_ACTION
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    RETIRED_SCHEDULE_PURPOSES,
    is_retired_fact,
    without_retired_boundary,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStatePartitionDescriptor,
    digest_partition_descriptors,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import LogPosition, SchemaVersion
from perdura.primitive.json import canonical_json

from .generation_upgrade import register_generation_migrator
from .record_payload import pack_record_payload, unpack_record_payload

type _Payload = JsonObject
# Returns the rewritten payload, the same object when nothing changed, or None
# to remove the record.
type _Rewrite = Callable[[_Payload], _Payload | None]

_RETIRED_INDEX = "idx_message_log_admission_wait_time"
_RETIRED_ACTION_KINDS = frozenset({"spawn", "code"})
_RETIRED_SUBSCRIPTION_FIELDS = (
    "pending_spawn_fire_id",
    "pending_spawn_fired_at",
    "active_spawn_operation_id",
    "active_spawn_fired_at",
    "spawn_failure_streak",
)
_KEPT_HOLDS = frozenset({"no_progress"})
_UPDATE_BATCH = 10_000
# The length a NeedsDecision reason may have, and the part of a webhook
# delivery that is printed beside it.
_REASON_CHARS = 2000
_EVENT_SHOWN_CHARS = 3000


@register_generation_migrator(from_generation=3, to_generation=4)
def retire_waits_and_event_actions(connection: sqlite3.Connection) -> None:
    connection.execute(f"DROP INDEX IF EXISTS {_RETIRED_INDEX}")
    scope = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if scope is not None and scope[0] == "context":
        # Read before the rewrite takes the actions away.
        cancelled = _cancelled_subscriptions(connection)
        retired_frames, spawn_inputs = _retired_inputs(connection)
        rewrites: tuple[tuple[ActorStatePartition, _Rewrite], ...] = (
            (ActorStatePartition.CONTEXT_EVENT_SUBSCRIPTION, _subscription),
            (ActorStatePartition.CONTEXT_WORK_ITEM, _work_item),
            (ActorStatePartition.CONTEXT_RUN, _run),
            (ActorStatePartition.CONTEXT_STEP, _step),
            (ActorStatePartition.CONTEXT_CURRENT_STEP, _step),
            (ActorStatePartition.CONTEXT_SCHEDULE, partial(_schedule, cancelled)),
            (ActorStatePartition.CONTEXT_OPERATION, _operation),
            (ActorStatePartition.CONTEXT_CURRENT_OPERATION, _operation),
            (ActorStatePartition.CONTEXT_RUN_INBOX_FRAME, _inbox_frame),
            (
                ActorStatePartition.CONTEXT_RUN_INBOX_DELIVERY,
                _without_messages(retired_frames),
            ),
            (
                ActorStatePartition.CONTEXT_CONVERSATION_INPUT,
                _without_messages(retired_frames | spawn_inputs),
            ),
        )
        removed = False
        for partition, rewrite in rewrites:
            removed = _rewrite_partition(connection, partition, rewrite) or removed
        if removed:
            _redigest_root(connection)
    connection.execute("PRAGMA user_version = 4")


def _subscription(record: _Payload) -> _Payload | None:
    subscription = record.get("subscription")
    if not isinstance(subscription, dict):
        return record
    action = subscription.get("action")
    kind = action.get("kind") if isinstance(action, dict) else None
    hold = record.get("spawn_hold")
    cancels = _loses_its_command(record)
    if (
        kind is None
        and "spawn_hold" not in record
        and not any(field in record for field in _RETIRED_SUBSCRIPTION_FIELDS)
    ):
        return record
    rewritten = {
        key: value
        for key, value in record.items()
        if key not in _RETIRED_SUBSCRIPTION_FIELDS and key != "spawn_hold"
    }
    if kind is not None:
        rewritten["subscription"] = {
            **subscription,
            "action": _cancelled_command(record)
            if cancels
            else _current_action(subscription),
        }
    if cancels:
        rewritten["cancelled"] = True
    elif hold in _KEPT_HOLDS:
        rewritten["hold"] = hold
    return rewritten


def _loses_its_command(record: _Payload) -> bool:
    """Whether this subscription would still run a command nothing runs now.

    One already cancelled, or with every firing used and its last command
    ended, has nothing left to lose.
    """

    subscription = record["subscription"]
    if not isinstance(subscription, dict) or record.get("cancelled"):
        return False
    action, source = subscription.get("action"), subscription.get("source")
    if not isinstance(action, dict) or action.get("kind") not in _RETIRED_ACTION_KINDS:
        return False
    if not isinstance(source, dict) or source.get("kind") != "timer":
        return True
    limit = 1 if source.get("schedule") == "at" else source.get("max_fires")
    fired, missed = record.get("fire_count", 0), record.get("missed_count", 0)
    if not (
        isinstance(limit, int) and isinstance(fired, int) and isinstance(missed, int)
    ):
        raise ValueError("A stored event subscription requires its firing counts")
    return (
        record.get("pending_spawn_fire_id") is not None
        or record.get("active_spawn_operation_id") is not None
        or not (fired >= limit or (limit == 1 and missed > 0))
    )


def _cancelled_command(record: _Payload) -> _Payload:
    """The function that prints a cancelled subscription and its command."""

    subscription = record["subscription"]
    if not isinstance(subscription, dict):
        raise ValueError("A stored event subscription requires its subscription")
    stated = json.dumps(
        {
            "subscription_id": subscription["subscription_id"],
            "name": subscription.get("name"),
            "source": subscription["source"],
            "fire_count": record.get("fire_count", 0),
            "action": subscription["action"],
        },
        ensure_ascii=False,
    )
    return {
        "name": CANCELLED_COMMAND_ACTION,
        "code": f"async def {CANCELLED_COMMAND_ACTION}(event):\n"
        f"    print({stated!r})\n",
    }


def _current_action(subscription: _Payload) -> _Payload | None:
    """The function that hands a `msg` action's text and event to the model.

    The Runtime's own instruction watches wake the Agent without a text.
    """

    action = subscription["action"]
    text = action.get("text") if isinstance(action, dict) else None
    if (
        subscription.get("origin") != "agent"
        or not isinstance(text, str)
        or not text.strip()
    ):
        return None
    # Two subscriptions share one namespace, so the name follows the text.
    name = f"message_{sha256(text.encode('utf-8')).hexdigest()[:12]}"
    source = subscription.get("source")
    lines = ["print(event)"]
    if isinstance(source, dict) and source.get("kind") == "webhook":
        # A delivery can be longer than a CodeRun's printed output.
        name = f"webhook_{name}"
        kept = f"{name}_event"
        lines = [
            f"global {kept}",
            f"{kept} = event",
            f"print('{kept} =', str(event)[:{_EVENT_SHOWN_CHARS}])",
        ]
    reason = text
    if len(text) > _REASON_CHARS:
        lines.append(f"print({text!r})")
        reason = f"{text[: _REASON_CHARS - 100]} [the whole text is in the output]"
    body = "".join(
        f"    {line}\n" for line in (*lines, f"raise NeedsDecision({reason!r})")
    )
    return {"name": name, "code": f"async def {name}(event):\n{body}"}


def _work_item(record: _Payload) -> _Payload | None:
    if "active_wait" not in record:
        return record
    return {key: value for key, value in record.items() if key != "active_wait"}


def _run(record: _Payload) -> _Payload | None:
    reason = record.get("wait_reason")
    if not isinstance(reason, dict) or "timeout_seconds" not in reason:
        return record
    return {
        **record,
        "wait_reason": {
            key: value for key, value in reason.items() if key != "timeout_seconds"
        },
    }


def _step(record: _Payload) -> _Payload | None:
    terminal = record.get("terminal")
    if not isinstance(terminal, dict):
        return record
    error = terminal.get("error")
    if not isinstance(error, dict):
        return record
    current = without_retired_boundary(error)
    if current is error:
        return record
    return {**record, "terminal": {**terminal, "error": current}}


def _cancelled_subscriptions(connection: sqlite3.Connection) -> frozenset[str]:
    """Name the live subscriptions whose action has no current form."""

    names: set[str] = set()
    for (payload_json,) in connection.execute(
        "SELECT payload_json FROM actor_state_record WHERE partition = ?",
        (ActorStatePartition.CONTEXT_EVENT_SUBSCRIPTION.value,),
    ):
        record = json.loads(unpack_record_payload(payload_json))
        if _loses_its_command(record):
            names.add(record["subscription"]["subscription_id"])
    return frozenset(names)


def _schedule(cancelled: frozenset[str], record: _Payload) -> _Payload | None:
    if record.get("purpose") in RETIRED_SCHEDULE_PURPOSES:
        return None
    target = record.get("target")
    if (
        record.get("phase") == "pending"
        and isinstance(target, dict)
        and target.get("subscription_id") in cancelled
    ):
        return {**record, "phase": "cancelled", "cancel_reason": "owner_cancelled"}
    return record


def _operation(record: _Payload) -> _Payload | None:
    origin = record.get("origin")
    if isinstance(origin, dict) and origin.get("kind") == "event":
        return None
    return record


def _retired_inputs(
    connection: sqlite3.Connection,
) -> tuple[frozenset[object], frozenset[object]]:
    """Name the frames about a retired wait, and those a spawned command left."""

    retired: set[object] = set()
    spawned: set[object] = set()
    for (payload_json,) in connection.execute(
        "SELECT payload_json FROM actor_state_record WHERE partition = ?",
        (ActorStatePartition.CONTEXT_RUN_INBOX_FRAME.value,),
    ):
        frame = json.loads(unpack_record_payload(payload_json))
        if is_retired_fact(frame["meta"]["name"], frame["payload"]):
            retired.add(frame["message_id"])
        elif frame["payload"].get("spawn_notice") is not None:
            spawned.add(frame["message_id"])
    return frozenset(retired), frozenset(spawned)


def _without_messages(message_ids: frozenset[object]) -> _Rewrite:
    def rewrite(record: _Payload) -> _Payload | None:
        return None if record.get("message_id") in message_ids else record

    return rewrite


def _inbox_frame(record: _Payload) -> _Payload | None:
    meta = record.get("meta")
    payload = record.get("payload")
    version = record.get("schema_version")
    if not (
        isinstance(meta, dict)
        and isinstance(name := meta.get("name"), str)
        and isinstance(payload, dict)
        and isinstance(version, int)
    ):
        return record
    if is_retired_fact(name, payload):
        return None
    chain = CONTEXT_MESSAGE_MIGRATIONS.get(parse_message_name(name))
    if chain is None or version == chain.current:
        return record
    migrated = chain.migrate_from(payload, from_version=SchemaVersion(version))
    return {
        **record,
        "schema_version": int(chain.current),
        "payload": migrated.payload,
    }


def _rewrite_partition(
    connection: sqlite3.Connection,
    partition: ActorStatePartition,
    rewrite: _Rewrite,
) -> bool:
    """Rewrite one partition's records; report whether any record was removed."""

    rows = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (partition.value,),
    ).fetchall()
    updates: list[tuple[str | bytes, str, str, str]] = []
    kept: list[str] = []
    removed: list[str] = []
    for key, payload_json in rows:
        record = json.loads(unpack_record_payload(payload_json))
        rewritten = rewrite(record)
        if rewritten is None:
            removed.append(key)
            continue
        kept.append(key)
        if rewritten is not record:
            payload = canonical_json(rewritten)
            updates.append(
                (
                    pack_record_payload(payload),
                    sha256(payload.encode("utf-8")).hexdigest(),
                    partition.value,
                    key,
                )
            )
    connection.executemany(
        "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
        "WHERE partition = ? AND record_key = ?",
        updates,
    )
    if not removed:
        return False
    connection.executemany(
        "DELETE FROM actor_state_record WHERE partition = ? AND record_key = ?",
        ((partition.value, key) for key in removed),
    )
    # Ordinals stay a gapless sequence in their previous order.
    moved = [(ordinal, key) for ordinal, key in enumerate(kept)]
    for start in range(0, len(moved), _UPDATE_BATCH):
        connection.executemany(
            "UPDATE actor_state_record SET ordinal = ? "
            "WHERE partition = ? AND record_key = ?",
            [
                (ordinal, partition.value, key)
                for ordinal, key in moved[start : start + _UPDATE_BATCH]
            ],
        )
    position = connection.execute(
        "SELECT position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()[0]
    connection.execute(
        "UPDATE actor_state_partition SET record_count = ?, "
        "last_changed_position = ? WHERE partition = ?",
        (len(kept), position, partition.value),
    )
    return True


def _redigest_root(connection: sqlite3.Connection) -> None:
    descriptors = tuple(
        ActorStatePartitionDescriptor(
            partition=ActorStatePartition(partition),
            record_count=count,
            last_changed_position=LogPosition(changed),
        )
        for partition, count, changed in connection.execute(
            "SELECT partition, record_count, last_changed_position "
            "FROM actor_state_partition ORDER BY partition"
        )
    )
    connection.execute(
        "UPDATE actor_state_root SET root_sha256 = ? WHERE singleton = 1",
        (str(digest_partition_descriptors(descriptors)),),
    )


__all__ = ["retire_waits_and_event_actions"]
