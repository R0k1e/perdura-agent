"""Read Context Messages recorded in the shape of an earlier release.

Schema version 1 of most of these Messages could state mechanisms that no longer
exist: a WorkItem wait, a timed suspend, an event subscription's `msg`,
`spawn` or `code` action, and the notice a spawned command left. Version 1 of a
posted or received Message, of a call and of a firing repeated what its row
holds. Version 2 is the current shape, and each chain reads version 1 as
version 2. The stored bytes never change, so raw history still shows what was
recorded.

Some version 1 facts are about a retired mechanism and nothing else, so they
have no current form. `is_retired_fact` names them: those waits and actions, and
the deliveries that were kept beside the Operations. They stay readable as raw
history, and typed readers pass over them.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.json_migration import (
    JsonFieldPath,
    JsonMigrationChain,
    JsonMigrationStep,
    JsonObjectMigration,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.primitive.identities import SchemaVersion

_FIRST = SchemaVersion(1)
_CURRENT = SchemaVersion(2)
_RETIRED_WORK_TRANSITIONS = frozenset({"wait_resolved", "wait_deadline_noticed"})
_RETIRED_LINE_FIELDS = (
    "wake_reason",
    "work_item_id",
    "registration_id",
    "resolution_ids",
    # The item says what it is about.
    "goal",
)
_RETIRED_FACTS = frozenset(
    {
        "run.suspend_deadline_reached",
        "work.wait.condition_failed",
        "work.wait.deadline_noticed",
        "work.wait.registered",
        "work.wait.reply_refused",
        "work.wait.resolved",
        "work.wait.withdrawn",
    }
)
_RETIRED_DELIVERY_FACTS = frozenset(
    {
        "communication.delivery_abandoned",
        "communication.delivery_attempted",
        "communication.delivery_failed",
        "communication.delivery_requested",
        "communication.delivery_succeeded",
    }
)
RETIRED_SCHEDULE_PURPOSES = frozenset({"work_deadline", "suspend_deadline"})
# Names whose version 1 payload decides whether the fact is a retired one.
_PAYLOAD_DECIDES = frozenset(
    {"context.changed", "schedule.registered", "syscall.requested"}
)


def without_retired_action(holder: JsonObject) -> JsonObject:
    """`holder` with a retired event action read as no action.

    A firing recorded then must not match, and so run, the function the
    upgraded subscription has now.
    """

    action = holder.get("action")
    if not isinstance(action, dict) or "kind" not in action:
        return holder
    return {**holder, "action": None}


def _fired(payload: JsonObject) -> JsonObject:
    """A firing of a released `spawn` action ran its command and woke nobody."""

    action = payload.get("action")
    if not isinstance(action, dict) or action.get("kind") != "spawn":
        return payload
    return {**payload, "runs_code": True}


def without_retired_boundary(error: JsonObject) -> JsonObject:
    """Read a released boundary refusal under the current WorkItem lifecycle."""

    refusal = error.get("boundary_refusal")
    if not isinstance(refusal, dict):
        return error
    held_by = refusal.get("held_by")
    holders = held_by if isinstance(held_by, list) else []
    if refusal.get("boundary") != "succeed" or any(
        isinstance(holder, dict) and holder.get("next_action") == "active_with_no_waker"
        for holder in holders
    ):
        return {**error, "boundary_refusal": None}
    kept: list[JsonValue] = []
    for holder in holders:
        if isinstance(holder, dict):
            current = {
                key: value for key, value in holder.items() if key != "wait_kind"
            }
            if current.get("phase") == "ready":
                current["phase"] = "active"
            kept.append(current)
        else:
            kept.append(holder)
    return {**error, "boundary_refusal": {**refusal, "held_by": kept}}


def is_retired_fact(name: str, payload: object) -> bool:
    """Whether a recorded fact is about a retired mechanism and nothing else."""

    return (
        name in _RETIRED_DELIVERY_FACTS
        or (
            name == "schedule.registered"
            and isinstance(payload, dict)
            and payload.get("purpose") == "delivery_retry"
        )
        or is_retired_wait_or_action(name, payload)
    )


def is_retired_wait_or_action(name: str, payload: object) -> bool:
    """Whether a recorded fact is about a WorkItem wait or an event action only."""

    if name in _RETIRED_FACTS:
        return True
    if not isinstance(payload, dict):
        return False
    if name == "schedule.registered":
        return payload.get("purpose") in RETIRED_SCHEDULE_PURPOSES
    if name == "syscall.requested":
        origin = payload.get("origin")
        return isinstance(origin, dict) and origin.get("kind") == "event"
    if name == "context.changed":
        lines = payload.get("lines")
        return isinstance(lines, list) and all(_is_wait_line(line) for line in lines)
    return False


def may_be_retired_fact(name: str) -> bool:
    """Whether `is_retired_fact` can hold for a Message of this name."""

    return name in _RETIRED_FACTS | _RETIRED_DELIVERY_FACTS | _PAYLOAD_DECIDES


def _is_wait_line(line: object) -> bool:
    return (
        isinstance(line, dict) and line.get("transition") in _RETIRED_WORK_TRANSITIONS
    )


def _current_lines(payload: JsonObject) -> JsonObject:
    lines = payload.get("lines")
    if not isinstance(lines, list):
        return payload
    kept: list[JsonValue] = [
        {key: value for key, value in line.items() if key not in _RETIRED_LINE_FIELDS}
        if isinstance(line, dict)
        else line
        for line in lines
        if not _is_wait_line(line)
    ]
    return {**payload, "lines": kept}


def _work_change(payload: JsonObject) -> JsonObject:
    change = payload.get("context_change")
    if not isinstance(change, dict):
        return payload
    current = _current_lines(change)
    return {
        **payload,
        "context_change": current if current.get("lines") != [] else None,
    }


def _subscription(payload: JsonObject) -> JsonObject:
    subscription = payload.get("subscription")
    if not isinstance(subscription, dict):
        return payload
    return {**payload, "subscription": without_retired_action(subscription)}


def _step_report(payload: JsonObject) -> JsonObject:
    error = payload.get("error")
    if not isinstance(error, dict):
        return payload
    return {**payload, "error": without_retired_boundary(error)}


def _step_exit(payload: JsonObject) -> JsonObject:
    migrated = dict(payload)
    for field in ("report", "terminal"):
        holder = payload.get(field)
        if isinstance(holder, dict):
            migrated[field] = _step_report(holder)
    return migrated


def _named_channel(payload: JsonObject) -> JsonObject:
    channel = payload.get("channel")
    if not isinstance(channel, dict):
        raise ValueError("A received Message states its Channel")
    return {**payload, "channel_id": channel.get("channel_id")}


def _named_call(payload: JsonObject) -> JsonObject:
    request = payload.get("request")
    if not isinstance(request, dict):
        raise ValueError("A recorded call states its request")
    return {**payload, "name": request.get("name")}


def _told_handle(payload: JsonObject) -> JsonObject:
    """A ready Handle says what went wrong, which only the end's error said."""

    ready, error = payload.get("handle_ready"), payload.get("error")
    if not isinstance(ready, dict) or not isinstance(error, dict):
        return payload
    return {
        **payload,
        "handle_ready": {**ready, "error_summary": error.get("agent_sentence")},
    }


def _chain(
    name: str,
    *removes: JsonFieldPath,
    introduces: tuple[JsonFieldPath, ...] = (),
    migrate: JsonObjectMigration | None = None,
) -> tuple[MessageName, JsonMigrationChain]:
    return parse_message_name(name), JsonMigrationChain(
        owner=name,
        version_field=None,
        baseline=_FIRST,
        current=_CURRENT,
        steps=(
            JsonMigrationStep(
                from_version=_FIRST,
                to_version=_CURRENT,
                removes=frozenset(removes),
                introduces=frozenset(introduces),
                migrate=migrate,
            ),
        ),
    )


# What the row of a Message holds; version 1 of its fact repeated it.
_FIELDS_OF_A_MESSAGE = (
    "sender_endpoint_id",
    "content",
    "attachments",
    "origin",
    "addressing",
    "alert",
)

_RUN_WAIT_TIMEOUT: JsonFieldPath = ("run", "wait_reason", "timeout_seconds")
# What the row of a call holds; version 1 of its facts repeated it.
_FIELDS_OF_A_REQUEST = (
    "context_id",
    "run_id",
    "request",
    "deadline_at",
    "host_handle_source_operation_id",
    "host_admission",
    "host_source_operation_id",
    "prompt",
    "definition",
)
_FIELDS_OF_AN_END = ("result", "error", "shell_execution", "value_ref", "spawn_notice")
_CALL_ENDS = ("cancelled", "failed", "outcome_unknown", "succeeded", "timed_out")

CONTEXT_MESSAGE_MIGRATIONS: Mapping[MessageName, JsonMigrationChain] = MappingProxyType(
    dict(
        (
            _chain(
                "communication.message_posted",
                *((field,) for field in _FIELDS_OF_A_MESSAGE),
            ),
            _chain("context.changed", migrate=_current_lines),
            _chain(
                "context.message_received",
                ("source_frame",),
                ("channel",),
                ("endpoints",),
                ("members",),
                ("attachments",),
                introduces=(("channel_id",),),
                migrate=_named_channel,
            ),
            _chain(
                "event.fired",
                ("source",),
                ("action",),
                introduces=(("runs_code",),),
                migrate=_fired,
            ),
            _chain(
                "event.source_condition_failed",
                ("source",),
                ("reason",),
                ("detail",),
            ),
            _chain("event.subscription_registered", migrate=_subscription),
            _chain("event.subscription_updated", migrate=_subscription),
            _chain("run.admitted", _RUN_WAIT_TIMEOUT),
            _chain("run.cancel_requested", _RUN_WAIT_TIMEOUT),
            _chain("run.failed", _RUN_WAIT_TIMEOUT),
            _chain("run.pause_requested", _RUN_WAIT_TIMEOUT),
            _chain("step.started", ("wait_resolutions",)),
            _chain(
                "step.exit_recorded",
                ("transition", "reason", "timeout_seconds"),
                migrate=_step_exit,
            ),
            _chain("step.report", migrate=_step_report),
            _chain(
                "syscall.requested",
                *((field,) for field in _FIELDS_OF_A_REQUEST),
                introduces=(("name",),),
                migrate=_named_call,
            ),
            *(
                _chain(
                    f"syscall.{end}",
                    *((field,) for field in _FIELDS_OF_AN_END),
                    migrate=_told_handle,
                )
                for end in _CALL_ENDS
            ),
            _chain("work.completed", migrate=_work_change),
            _chain("work.created", migrate=_work_change),
            _chain("work.started", migrate=_work_change),
        )
    )
)
"""The version 1 to 2 chain of every Context Message that has one."""


def context_message_version(name: MessageName) -> SchemaVersion:
    """The schema version the running Context writes for one Message name."""

    return _CURRENT if name in CONTEXT_MESSAGE_MIGRATIONS else _FIRST


__all__ = [
    "CONTEXT_MESSAGE_MIGRATIONS",
    "RETIRED_SCHEDULE_PURPOSES",
    "context_message_version",
    "is_retired_fact",
    "is_retired_wait_or_action",
    "may_be_retired_fact",
    "without_retired_boundary",
]
