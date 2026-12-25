"""What the storage upgrade leaves of an event subscription's retired action."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import sqlite3
from hashlib import sha256
from pathlib import Path
from types import FunctionType

import anyio
import pytest
from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import EventSubscriptionStatus, SubscriptionHoldReason
from perdura.infra.persistence.message_log.record_payload import (
    pack_record_payload,
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.retired_waits_and_actions_upgrade import (
    retire_waits_and_event_actions,
)
from perdura.kernel.context.code_run_state import NeedsDecision
from perdura.kernel.context.events.models import EventState, EventSubscriptionRecord
from perdura.kernel.context.events.registration import (
    action_program,
    cancelled_commands_program,
)
from perdura.primitive.json import canonical_json

pytestmark = pytest.mark.contract_family("runtime.storage")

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
            "CREATE TABLE actor_state_root (singleton, scope);"
            "INSERT INTO actor_state_root VALUES (1, 'context');"
            "CREATE TABLE actor_state_record (partition, record_key, ordinal,"
            " payload_json, payload_sha256);"
        )
        connection.execute(
            "INSERT INTO actor_state_record VALUES (?, 'event:1', 0, ?, ?)",
            (
                "context.event_subscription",
                pack_record_payload(text),
                sha256(text.encode("utf-8")).hexdigest(),
            ),
        )
        retire_waits_and_event_actions(connection, Path(":memory:"))
        ((payload,),) = connection.execute(
            "SELECT payload_json FROM actor_state_record"
        ).fetchall()
    return EventSubscriptionRecord.model_validate_json(unpack_record_payload(payload))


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


@pytest.mark.parametrize("action", [_SPAWN, _CODE], ids=["spawn", "code"])
def test_a_cancelled_command_is_named_with_its_schedule(action: JsonObject) -> None:
    record = _upgraded(action, fire_count=1)
    assert record.status is EventSubscriptionStatus.CANCELLED
    cancelled = cancelled_commands_program(EventState(subscriptions=(record,)))
    assert cancelled is not None
    subscription_ids, program = cancelled
    assert subscription_ids == (record.subscription.subscription_id,)
    _, output, _ = _run(program)
    stated = json.loads(output)
    assert stated["source"] == _TIMER
    assert stated["action"] == action


@pytest.mark.parametrize("reason", ["consecutive_failures", "outcome_unknown"])
def test_a_paused_command_is_cancelled_and_named_as_paused(reason: str) -> None:
    record = _upgraded(_SPAWN, spawn_failure_streak=3, spawn_hold=reason)
    assert record.status is EventSubscriptionStatus.CANCELLED
    cancelled = cancelled_commands_program(EventState(subscriptions=(record,)))
    assert cancelled is not None
    request, output, _ = _run(cancelled[1])
    assert json.loads(output)["paused"] == reason
    assert "Ask the person before you subscribe a paused one again" in request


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
    assert cancelled_commands_program(EventState(subscriptions=(record,))) is None


def test_a_command_still_due_at_its_last_firing_is_named() -> None:
    record = _upgraded(
        _SPAWN, fire_count=2, pending_spawn_fire_id="fired", pending_spawn_fired_at=1.0
    )
    assert cancelled_commands_program(EventState(subscriptions=(record,))) is not None
