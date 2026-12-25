"""What the storage upgrade leaves of an event subscription's retired action."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import sqlite3
from hashlib import sha256
from types import FunctionType, SimpleNamespace

import anyio
import pytest
from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import EventSubscriptionStatus, SubscriptionHoldReason
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.shell_arguments import bind_shell_spawn
from perdura.infra.persistence.message_log.payload_bytes import encode_payload_bytes
from perdura.infra.persistence.message_log.record_payload import (
    pack_record_payload,
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.retired_waits_and_actions_upgrade import (
    retire_waits_and_event_actions,
)
from perdura.kernel.context.code_run_state import NeedsDecision
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.registration import (
    action_program,
    cancelled_commands_program,
)
from perdura.primitive.json import canonical_json

_TIMER: JsonObject = {
    "kind": "timer",
    "schedule": "every",
    "seconds": 60.0,
    "max_fires": 2,
}
_WEBHOOK: JsonObject = {"kind": "webhook", "endpoint_id": "orders"}
_SPAWN: JsonObject = {
    "kind": "spawn",
    "call": {"command": ["date"], "env": [], "input": None, "timeout": 30},
}


def _upgraded(
    action: JsonObject,
    source: JsonObject = _TIMER,
    *,
    origin: str = "agent",
    operations: tuple[JsonObject, ...] = (),
    schedules: tuple[JsonObject, ...] = (),
    **facts: object,
) -> EventSubscriptionRecord:
    """One stored subscription after the upgrade step."""

    record: dict[str, object] = {
        "subscription": {
            "subscription_id": "event:1",
            "owner_context_id": "context",
            "registered_by_run_id": None,
            "source": source,
            "filesystem_source": None,
            "action": action,
            "origin": origin,
            "name": None,
        },
        "registered_message_id": "registered",
        "cancelled": False,
        "fire_count": 0,
        "missed_count": 0,
        "last_fired_message_id": None,
        "pending_spawn_fire_id": None,
        "pending_spawn_fired_at": None,
        "active_spawn_operation_id": None,
        "active_spawn_fired_at": None,
        "spawn_failure_streak": 0,
        "spawn_hold": None,
        **facts,
    }
    text = canonical_json(record)
    with contextlib.closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            "CREATE TABLE actor_state_root (singleton, scope, position);"
            "INSERT INTO actor_state_root VALUES (1, 'context', 1);"
            "CREATE TABLE actor_state_partition (partition, record_count,"
            " last_changed_position);"
            "CREATE TABLE actor_state_record (partition, record_key, ordinal,"
            " payload_json, payload_sha256);"
            "CREATE TABLE message_log (seq, name, occurred_at, data_json);"
        )
        connection.executemany(
            "INSERT INTO message_log VALUES (?, ?, ?, ?)",
            (
                (1, "event.subscription_registered", 10.0, _payload(record)),
                (2, "event.fired", 20.0, _payload({"subscription_id": "event:1"})),
                (3, "event.fired", 30.0, _payload({"subscription_id": "event:1"})),
            ),
        )
        stored = (
            ("context.event_subscription", "event:1", text),
            *(
                ("context.operation", str(item["operation_id"]), canonical_json(item))
                for item in operations
            ),
            *(
                ("context.schedule", str(item["schedule_id"]), canonical_json(item))
                for item in schedules
            ),
        )
        connection.executemany(
            "INSERT INTO actor_state_record VALUES (?, ?, 0, ?, ?)",
            (
                (
                    partition,
                    key,
                    pack_record_payload(payload),
                    sha256(payload.encode("utf-8")).hexdigest(),
                )
                for partition, key, payload in stored
            ),
        )
        retire_waits_and_event_actions(connection)
        _UPGRADED_SCHEDULES[:] = [
            json.loads(unpack_record_payload(payload))
            for (payload,) in connection.execute(
                "SELECT payload_json FROM actor_state_record "
                "WHERE partition = 'context.schedule'"
            )
        ]
        ((payload,),) = connection.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = 'context.event_subscription'"
        ).fetchall()
    return EventSubscriptionRecord.model_validate_json(unpack_record_payload(payload))


def _payload(fact: dict[str, object]) -> bytes:
    return encode_payload_bytes(json.dumps(fact))


# The schedules the last `_upgraded` call left.
_UPGRADED_SCHEDULES: list[JsonObject] = []


def _run(program: str, event: object = None) -> tuple[str, str, dict[str, object]]:
    """Run one firing's program; return its reason, its output and its names."""

    names: dict[str, object] = {
        "NeedsDecision": NeedsDecision,
        "args": {"event": event},
    }
    code = compile(program, "firing", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    firing = FunctionType(code, names)
    output = io.StringIO()
    with contextlib.redirect_stdout(output), pytest.raises(NeedsDecision) as raised:
        anyio.run(firing)
    return raised.value.request.reason, output.getvalue(), names


@pytest.mark.parametrize(
    "text",
    [
        "Summarize yesterday's mail",
        'Say "hi"\nthen \\n: \t{done} \'\'\' """',
        "整理昨天的邮件 — \u2028 è 🙂",
    ],
)
def test_a_message_action_hands_over_its_text_and_the_event(text: str) -> None:
    record = _upgraded({"kind": "msg", "text": text})
    assert record.status is EventSubscriptionStatus.ACTIVE
    assert record.subscription.action is not None
    reason, output, _ = _run(
        action_program(record.subscription.action), {"fire_ordinal": 1}
    )
    assert reason == text
    assert "'fire_ordinal': 1" in output


def test_a_text_longer_than_a_reason_is_printed_whole() -> None:
    text = "Check every line. " * 150
    record = _upgraded({"kind": "msg", "text": text})
    assert record.subscription.action is not None
    reason, output, _ = _run(action_program(record.subscription.action))
    assert text.startswith(reason[:1000])
    assert text in output


def test_a_long_webhook_delivery_stays_readable_by_name() -> None:
    record = _upgraded({"kind": "msg", "text": "Handle the order"}, _WEBHOOK)
    event = {"event_name": "order", "payload": {"lines": ["x" * 40] * 500}}
    assert record.subscription.action is not None
    reason, output, names = _run(action_program(record.subscription.action), event)
    assert reason == "Handle the order"
    name = output.split(" = ", 1)[0]
    assert names[name] == event


def test_two_texts_have_two_functions() -> None:
    first = _upgraded({"kind": "msg", "text": "first"}).subscription.action
    second = _upgraded({"kind": "msg", "text": "second"}).subscription.action
    assert first is not None and second is not None
    assert first.name != second.name


def test_the_runtimes_own_watch_gets_no_function() -> None:
    record = _upgraded({"kind": "msg", "text": "Read it again"}, origin="runtime")
    assert record.subscription.action is None
    assert record.status is EventSubscriptionStatus.ACTIVE


_CODE: JsonObject = {
    "kind": "code",
    "name": "Normalize",
    "program": "print('go')",
    "arguments_ref": {},
    "arguments_excerpt": "{}",
}


def test_a_cancelled_code_action_is_named_with_its_schedule() -> None:
    action = _CODE
    record = _upgraded(action, fire_count=1)
    assert record.status is EventSubscriptionStatus.CANCELLED
    cancelled = cancelled_commands_program((record,))
    assert cancelled is not None
    subscription_ids, program = cancelled
    assert subscription_ids == (record.subscription.subscription_id,)
    _, output, _ = _run(program)
    stated = json.loads(output)
    assert stated["source"] == _TIMER
    assert stated["action"] == action


@pytest.mark.parametrize("reason", list(SubscriptionHoldReason))
def test_a_paused_message_stays_paused_for_its_reason(
    reason: SubscriptionHoldReason,
) -> None:
    # A released subscription kept its pause when its command became a message.
    record = _upgraded(
        {"kind": "msg", "text": "Look at the door"}, spawn_hold=reason.value
    )
    assert record.status is EventSubscriptionStatus.PAUSED
    assert record.hold is reason


@pytest.mark.parametrize(
    "facts", [{"fire_count": 2}, {"cancelled": True}], ids=["used", "cancelled"]
)
def test_a_finished_command_is_not_named(facts: dict[str, object]) -> None:
    record = _upgraded(_SPAWN, **facts)
    assert record.status is not EventSubscriptionStatus.ACTIVE
    assert cancelled_commands_program((record,)) is None


def _fire(
    record: EventSubscriptionRecord, exit_code: int = 0
) -> tuple[list[dict[str, object]], str]:
    """Run one firing of a converted command; return its calls and output."""

    calls: list[dict[str, object]] = []

    async def spawn(command: list[str], **options: object) -> dict[str, object]:
        # What the Agent's `shell.spawn` binds, so a stored secret reference
        # reaches it as one.
        calls.append(bind_shell_spawn({"command": command, **options}).model_dump())
        return {"exit_code": exit_code, "stdout": "marked\n", "stderr": "disk full"}

    assert record.subscription.action is not None
    program = action_program(record.subscription.action)
    names: dict[str, object] = {
        "shell": SimpleNamespace(spawn=spawn),
        "args": {"event": None},
    }
    code = compile(program, "firing", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        anyio.run(FunctionType(code, names))
    return calls, output.getvalue()


def test_a_command_runs_the_same_call_on_each_firing() -> None:
    action: JsonObject = {
        "kind": "spawn",
        "call": {
            "command": ["bash", "-c", "echo x >> marks.txt"],
            "env": [
                ["LEDGER", "main"],
                ["TOKEN", {"kind": "opaque_secret_ref", "name": "ledger-token"}],
            ],
            "input": "y\n",
            "timeout": None,
        },
    }
    record = _upgraded(action, fire_count=1, missed_count=2)
    assert record.status is EventSubscriptionStatus.ACTIVE
    assert (record.fire_count, record.missed_count) == (1, 2)
    assert cancelled_commands_program((record,)) is None
    calls, output = _fire(record)
    assert calls == [
        {
            "command": ("bash", "-c", "echo x >> marks.txt"),
            "timeout": None,
            "env": (
                ("LEDGER", "main"),
                ("TOKEN", OpaqueSecretRef(name="ledger-token").model_dump()),
            ),
            "input": "y\n",
        }
    ]
    assert output == "marked\n\n"


def test_a_failed_command_fails_its_firing() -> None:
    record = _upgraded(_SPAWN)
    with pytest.raises(RuntimeError, match="exited with 3: disk full"):
        _fire(record, exit_code=3)


@pytest.mark.parametrize("reason", list(SubscriptionHoldReason))
def test_a_paused_command_stays_paused_for_its_reason(
    reason: SubscriptionHoldReason,
) -> None:
    record = _upgraded(
        _SPAWN,
        fire_count=5,
        spawn_failure_streak=3,
        spawn_hold=reason.value,
    )
    assert record.status is EventSubscriptionStatus.PAUSED
    assert record.hold is reason
    assert record.subscription.action is not None


_NEXT_TIME: JsonObject = {
    "schedule_id": "next",
    "purpose": "event_timer",
    "phase": "pending",
    "due_at": 2.0,
    "target": {"subscription_id": "event:1", "fire_ordinal": 2},
}


@pytest.mark.parametrize(
    ("phase", "status", "next_time"),
    [
        ("executing", EventSubscriptionStatus.PAUSED, "cancelled"),
        ("request_committed", EventSubscriptionStatus.ACTIVE, "pending"),
    ],
    ids=["started", "not-started"],
)
def test_a_command_open_at_the_stop_goes_on_as_a_restart_left_it(
    phase: str, status: EventSubscriptionStatus, next_time: str
) -> None:
    """A started command is of unknown outcome; one not started never ran."""

    record = _upgraded(
        _SPAWN,
        fire_count=1,
        active_spawn_operation_id="op",
        active_spawn_fired_at=1.0,
        operations=(
            {
                "operation_id": "op",
                "phase": phase,
                "origin": {
                    "kind": "event",
                    "subscription_id": "event:1",
                    "fired_message_id": "fired",
                },
            },
        ),
        schedules=(_NEXT_TIME,),
    )
    assert record.status is status
    assert [item["phase"] for item in _UPGRADED_SCHEDULES] == [next_time]


def test_a_subscription_takes_its_times_from_its_facts() -> None:
    record = _upgraded({"kind": "msg", "text": "Look."})

    assert (record.registered_at, record.last_fired_at) == (10.0, 30.0)
