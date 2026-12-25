"""Upgrade transform: retire WorkItem waits, timed suspends and old event actions.

A revision 1 store can hold records of mechanisms that no
longer exist. This step rewrites them to the shapes the running Context writes
now, or removes them where nothing replaces them:

- the admission-wait log index is dropped;
- a WorkItem's registered wait, a Run wait's timeout and a Step failure's
  wait-boundary refusal are removed;
- an Operation an event `spawn` action started is claimed by the firing it ran
  for, so the firing still states how its command ended. No CodeRun is made up
  for it, so it counts toward no failure limit;
- an Agent's event subscription with a `msg` action gets a function that
  raises `NeedsDecision` with the text, so each firing still hands the model
  the text and the event; the Runtime's own instruction watches lose their
  action and wake the model with the event;
- a subscription with a `spawn` action gets a function that runs the same
  command with the same arguments through `shell.spawn`, and fails when the
  command does. It keeps its name, source, counts and next time; one v0.1.4
  paused stays paused. A firing v0.1.4 selected and had not started runs once,
  as a v0.1.4 restart ran it; one whose command had started is not run again,
  and the subscription is paused, as a v0.1.4 restart paused it;
- a subscription takes the time it was registered and the time it last fired
  from their facts, and from its schedules the time it waits for or, paused,
  the time its rhythm counts on from. Schedules have no record of their own now;
- a live subscription with a `code` action has no current form: no released
  build ran one. It is cancelled, and its action becomes
  a function that prints the original, from which the running Context tells the
  Agent once;
- an inbox frame's payload takes the current shape of its Message. A frame
  about a retired wait is removed with its deliveries. The end of an event
  `spawn` command is claimed by the Run it was assigned to, which answers it;
  one assigned to no Run stays unclaimed, for the next turn to answer, as the
  next Run of v0.1.4 answered it.

Record payloads are read unpacked and written back packed as the current format
stores them, with the digest of the unpacked canonical text. The log is
untouched.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from functools import partial
from hashlib import sha256
from typing import NamedTuple

from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.syscall import OperationOriginKind
from perdura.abi.json import JsonObject
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.events import SubscriptionHoldReason
from perdura.abi.tool.shell_arguments import DEFAULT_SHELL_TIMEOUT_SECONDS
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_REGISTERED,
)
from perdura.kernel.context.events.registration import CANCELLED_COMMAND_ACTION
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    is_retired_wait_or_action,
    without_retired_boundary,
)
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel, ConfigDict

from .payload_bytes import decode_payload_bytes
from .record_payload import unpack_record_payload
from .released_upgrade.stored_records import delete_records, rewrite_record
from .retired_partitions import RetiredPartition

type _Payload = JsonObject
# Returns the rewritten payload, the same object when nothing changed, or None
# to remove the record.
type _Rewrite = Callable[[_Payload], _Payload | None]

_RETIRED_INDEX = "idx_message_log_admission_wait_time"
_RETIRED_SUBSCRIPTION_FIELDS = (
    "last_fired_message_id",
    "pending_spawn_fire_id",
    "pending_spawn_fired_at",
    "active_spawn_operation_id",
    "active_spawn_fired_at",
    "spawn_failure_streak",
)
_OUTCOME_UNKNOWN = SubscriptionHoldReason.OUTCOME_UNKNOWN.value
# The end of a failed command's error output that its failure states.
_FAILURE_CHARS = 2000
# The length a NeedsDecision reason may have, and the part of a webhook
# delivery that is printed beside it.
_REASON_CHARS = 2000
_EVENT_SHOWN_CHARS = 3000


def retire_waits_and_event_actions(connection: sqlite3.Connection) -> None:
    connection.execute(f"DROP INDEX IF EXISTS {_RETIRED_INDEX}")
    scope = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if scope is not None and scope[0] == "context":
        # Read before the rewrite takes the actions away.
        started = _started_commands(connection)
        _carry_selected_firings(connection, started)
        retired_frames, spawn_inputs = _retired_inputs(connection)
        rewrites: tuple[tuple[RetiredPartition, _Rewrite], ...] = (
            (
                RetiredPartition.EVENT_SUBSCRIPTION,
                partial(
                    _dated_subscription,
                    _event_times(connection),
                    _timer_times(connection),
                    started,
                ),
            ),
            (RetiredPartition.WORK_ITEM, _work_item),
            (RetiredPartition.RUN, _run),
            (RetiredPartition.STEP, _step),
            (RetiredPartition.CURRENT_STEP, _step),
            (RetiredPartition.OPERATION, _operation),
            (RetiredPartition.CURRENT_OPERATION, _operation),
            (RetiredPartition.RUN_INBOX_FRAME, _inbox_frame),
            (
                RetiredPartition.RUN_INBOX_DELIVERY,
                _without_messages(retired_frames),
            ),
            (
                RetiredPartition.CONVERSATION_INPUT,
                partial(_conversation_input, retired_frames, spawn_inputs),
            ),
        )
        for partition, rewrite in rewrites:
            _rewrite_partition(connection, partition, rewrite)


def _event_times(connection: sqlite3.Connection) -> Mapping[str, _Payload]:
    """When each subscription was registered, and when it fired last."""

    times: dict[str, _Payload] = {}
    for name, at, payload in connection.execute(
        "SELECT name, occurred_at, data_json FROM message_log "
        "WHERE name IN (?, ?) ORDER BY seq",
        (EVENT_SUBSCRIPTION_REGISTERED, EVENT_FIRED),
    ):
        fact = json.loads(decode_payload_bytes(payload))
        if name == EVENT_SUBSCRIPTION_REGISTERED:
            times[fact["subscription"]["subscription_id"]] = {"registered_at": at}
        else:
            times[fact["subscription_id"]]["last_fired_at"] = at
    return times


class _ScheduleTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    subscription_id: str


class _TimerSchedule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    phase: str
    due_at: float
    target: _ScheduleTarget


class _TimerTimes(NamedTuple):
    """What the schedules of one subscription say."""

    pending: float | None
    latest: float


def _timer_times(connection: sqlite3.Connection) -> Mapping[str, _TimerTimes]:
    """The time each timer waits for, and the latest it was ever set for."""

    times: dict[str, _TimerTimes] = {}
    for (payload_json,) in connection.execute(
        "SELECT payload_json FROM actor_state_record WHERE partition = ?",
        (RetiredPartition.SCHEDULE.value,),
    ):
        stored = json.loads(unpack_record_payload(payload_json))
        if stored["purpose"] != "event_timer":
            continue
        schedule = _TimerSchedule.model_validate(stored)
        before = times.get(schedule.target.subscription_id)
        times[schedule.target.subscription_id] = _TimerTimes(
            pending=schedule.due_at
            if schedule.phase == "pending"
            else before and before.pending,
            latest=max(schedule.due_at, before.latest if before else schedule.due_at),
        )
    return times


def _dated_subscription(
    events: Mapping[str, _Payload],
    timers: Mapping[str, _TimerTimes],
    started: frozenset[str],
    record: _Payload,
) -> _Payload | None:
    """The subscription, with the times only its facts and schedules said."""

    current = _subscription(started, record)
    subscription = record.get("subscription")
    if current is None or not isinstance(subscription, dict):
        return current
    identity = str(subscription["subscription_id"])
    if (dates := events.get(identity)) is None:
        raise ValueError(
            "a stored event subscription requires its registration in the log; "
            f"subscription_id={identity!r}"
        )
    dated = {**current, **dates}
    if (timer := timers.get(identity)) is not None:
        # A resumed interval counts on from the latest time.
        due = timer.latest if dated.get("hold") else timer.pending
        if due is not None:
            dated["due_at"] = due
    return dated


def _subscription(started: frozenset[str], record: _Payload) -> _Payload | None:
    subscription = record.get("subscription")
    if not isinstance(subscription, dict):
        return record
    action = subscription.get("action")
    kind = action.get("kind") if isinstance(action, dict) else None
    hold = record.get("spawn_hold")
    if subscription.get("subscription_id") in started:
        hold = _OUTCOME_UNKNOWN
    cancels = _loses_its_code(record)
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
            else _command_function(subscription)
            if kind == "spawn"
            else _current_action(subscription),
        }
    if cancels:
        rewritten["cancelled"] = True
    elif hold is not None:
        rewritten["hold"] = hold
    return rewritten


class _StoredCall(BaseModel):
    """What a released `spawn` action stored of its `ShellSpawnArguments`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    command: list[str]
    timeout: int | None = DEFAULT_SHELL_TIMEOUT_SECONDS
    # A value is its text, or the stored form of an `OpaqueSecretRef`.
    env: list[tuple[str, str | dict[str, str]]] = []
    input: str | dict[str, str] | None = None


class _StoredSubscriptionId(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    subscription_id: str


class _StoredSubscription(BaseModel):
    """The fields of a released subscription that decide what its command does."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    subscription: _StoredSubscriptionId
    cancelled: bool = False
    active_spawn_operation_id: str | None = None
    pending_spawn_fire_id: str | None = None
    spawn_hold: str | None = None


class _StoredOperation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    operation_id: str
    phase: str


def _command_function(subscription: _Payload) -> _Payload:
    """The function that runs a `spawn` action's command, as v0.1.4 ran it.

    It calls `shell.spawn` with the same argv, timeout, environment and input,
    under the permissions in force when it runs. A command that exits with
    another status than 0 fails its firing, which tells the Agent, as v0.1.4
    told the owner.
    """

    action = subscription["action"]
    call = _StoredCall.model_validate(
        action.get("call") if isinstance(action, dict) else None
    )
    identity = str(subscription["subscription_id"]).encode("utf-8")
    name = f"released_command_{sha256(identity).hexdigest()[:12]}"
    arguments = [repr(call.command), f"timeout={call.timeout!r}"]
    if call.env:
        arguments.append(f"env={dict(call.env)!r}")
    if call.input is not None:
        arguments.append(f"input={call.input!r}")
    body = (
        f"    finished = await shell.spawn({', '.join(arguments)})\n"
        "    if finished['stdout']:\n"
        "        print(finished['stdout'])\n"
        "    if finished['exit_code'] != 0:\n"
        "        raise RuntimeError(\n"
        "            'The command exited with ' + str(finished['exit_code']) + ': '\n"
        f"            + str(finished['stderr'])[-{_FAILURE_CHARS}:]\n"
        "        )\n"
    )
    return {"name": name, "code": f"async def {name}(event):\n{body}"}


def _loses_its_code(record: _Payload) -> bool:
    """Whether this subscription still holds a `code` action nothing runs.

    One already cancelled, or with every firing used, has nothing left to lose.
    """

    subscription = record["subscription"]
    if not isinstance(subscription, dict) or record.get("cancelled"):
        return False
    action, source = subscription.get("action"), subscription.get("source")
    if not isinstance(action, dict) or action.get("kind") != "code":
        return False
    if not isinstance(source, dict) or source.get("kind") != "timer":
        return True
    limit = 1 if source.get("schedule") == "at" else source.get("max_fires")
    fired, missed = record.get("fire_count", 0), record.get("missed_count", 0)
    if not (
        (limit is None or isinstance(limit, int))
        and isinstance(fired, int)
        and isinstance(missed, int)
    ):
        raise ValueError("A stored event subscription requires its firing counts")
    return limit is None or not (fired >= limit or (limit == 1 and missed > 0))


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


def _subscription_records(connection: sqlite3.Connection) -> list[_Payload]:
    return [
        json.loads(unpack_record_payload(payload_json))
        for (payload_json,) in connection.execute(
            "SELECT payload_json FROM actor_state_record WHERE partition = ?",
            (RetiredPartition.EVENT_SUBSCRIPTION.value,),
        )
    ]


def _stored_subscriptions(
    connection: sqlite3.Connection,
) -> list[_StoredSubscription]:
    return [
        _StoredSubscription.model_validate(record)
        for record in _subscription_records(connection)
    ]


def _started_commands(connection: sqlite3.Connection) -> frozenset[str]:
    """Name the subscriptions whose command was running when v0.1.4 stopped.

    A v0.1.4 restart settled such a command as of unknown outcome and paused
    its subscription. One recorded but not started was cancelled unrun, and
    the subscription went on.
    """

    active = {
        record.active_spawn_operation_id: record.subscription.subscription_id
        for record in _stored_subscriptions(connection)
        if record.active_spawn_operation_id is not None and not record.cancelled
    }
    if not active:
        return frozenset()
    started: set[str] = set()
    for (payload_json,) in connection.execute(
        "SELECT payload_json FROM actor_state_record WHERE partition = ?",
        (RetiredPartition.OPERATION.value,),
    ):
        operation = _StoredOperation.model_validate_json(
            unpack_record_payload(payload_json)
        )
        subscription_id = active.get(operation.operation_id)
        if subscription_id is not None and operation.phase != "request_committed":
            started.add(subscription_id)
    return frozenset(started)


def _carry_selected_firings(
    connection: sqlite3.Connection, started: frozenset[str]
) -> None:
    """Keep the firings v0.1.4 selected for a command and had not started.

    They wait in a temporary table that the step keeping pending firings reads
    on the same connection.

    A v0.1.4 restart ran each such firing once, when its Context was open and
    not paused; a subscription paused here loses it, as v0.1.4's pause did.
    """

    connection.execute(
        "CREATE TABLE IF NOT EXISTS temp.released_command_firing "
        "(message_id TEXT PRIMARY KEY)"
    )
    connection.executemany(
        "INSERT INTO temp.released_command_firing (message_id) VALUES (?)",
        (
            (record.pending_spawn_fire_id,)
            for record in _stored_subscriptions(connection)
            if record.pending_spawn_fire_id is not None
            and not record.cancelled
            and record.spawn_hold is None
            and record.subscription.subscription_id not in started
        ),
    )


def carried_command_firings(connection: sqlite3.Connection) -> frozenset[str]:
    """The firings of a released command that still run once, read once."""

    exists = connection.execute(
        "SELECT 1 FROM temp.sqlite_master WHERE type = 'table' AND name = ?",
        ("released_command_firing",),
    ).fetchone()
    if exists is None:
        return frozenset()
    carried = frozenset(
        message_id
        for (message_id,) in connection.execute(
            "SELECT message_id FROM temp.released_command_firing"
        )
    )
    connection.execute("DROP TABLE temp.released_command_firing")
    return carried


def _operation(record: _Payload) -> _Payload | None:
    """The command of a firing, named by the firing's Message as its claim."""

    origin = record.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "event":
        return record
    return {
        **record,
        "origin": {
            "kind": OperationOriginKind.CODE_RUN.value,
            "claim_message_id": origin["fired_message_id"],
        },
    }


def _retired_inputs(
    connection: sqlite3.Connection,
) -> tuple[frozenset[object], frozenset[object]]:
    """Name the frames about a retired wait, and those a spawned command left."""

    retired: set[object] = set()
    spawned: set[object] = set()
    for (payload_json,) in connection.execute(
        "SELECT payload_json FROM actor_state_record WHERE partition = ?",
        (RetiredPartition.RUN_INBOX_FRAME.value,),
    ):
        frame = json.loads(unpack_record_payload(payload_json))
        if is_retired_wait_or_action(frame["meta"]["name"], frame["payload"]):
            retired.add(frame["message_id"])
        elif frame["payload"].get("spawn_notice") is not None:
            spawned.add(frame["message_id"])
    return frozenset(retired), frozenset(spawned)


def _without_messages(message_ids: frozenset[object]) -> _Rewrite:
    def rewrite(record: _Payload) -> _Payload | None:
        return None if record.get("message_id") in message_ids else record

    return rewrite


def _conversation_input(
    retired: frozenset[object], spawned: frozenset[object], record: _Payload
) -> _Payload | None:
    message_id = record.get("message_id")
    if message_id in retired:
        return None
    if message_id not in spawned:
        return record
    run_id = record.get("assigned_run_id")
    if run_id is None:
        return record
    return {
        **record,
        "claimed_by": {"kind": InputClaimKind.RUN.value, "consumer_id": run_id},
    }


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
    if is_retired_wait_or_action(name, payload):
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
    partition: RetiredPartition,
    rewrite: _Rewrite,
) -> None:
    """Rewrite one partition's records; one rewritten to nothing is removed."""

    rows = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (partition.value,),
    ).fetchall()
    removed: list[str] = []
    for key, payload_json in rows:
        record = json.loads(unpack_record_payload(payload_json))
        rewritten = rewrite(record)
        if rewritten is None:
            removed.append(key)
        elif rewritten is not record:
            rewrite_record(connection, partition.value, key, rewritten)
    delete_records(connection, partition.value, removed)


__all__ = ["carried_command_firings", "retire_waits_and_event_actions"]
