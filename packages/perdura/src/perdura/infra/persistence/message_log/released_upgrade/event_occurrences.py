"""Write what occurred for each subscription, in the upgrade of a released store.

A released log says it in its facts. No release knew a function as an action:
the subscriptions whose command became one hold it since an earlier transform,
and here it gets a record of its own, which the subscription names. Of the past
firings only a command that was selected and not started still waits.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator

from perdura.abi.execution.done_when import ConditionRejection
from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSourceValue,
    SubscriptionId,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
)
from perdura.kernel.context.events.models import (
    EventActionId,
    EventSubscriptionRecord,
    event_action_id,
)
from perdura.kernel.context.events.occurrences import EventOccurrence, SourceRefusal
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter

from ..payload_bytes import decode_payload_bytes
from ..retired_partitions import RetiredPartition
from ..retired_waits_and_actions_upgrade import carried_command_firings
from .retired import retired_payloads, write_retired
from .stored_records import released_records, rewrite_record

_JSON_OBJECT = TypeAdapter(JsonObject)


class _Fired(BaseModel):
    """A released firing, which said what occurred."""

    model_config = ConfigDict(frozen=True)

    subscription_id: SubscriptionId
    source: EventSourceValue


def _command_selected(said: JsonObject) -> bool | None:
    """What a released `spawn` action did with a firing: run its command or not."""

    action = said.get("action")
    if not isinstance(action, dict) or action.get("kind") != "spawn":
        return None
    return bool(action["selected"])


class _Refused(BaseModel):
    model_config = ConfigDict(frozen=True)

    subscription_id: SubscriptionId
    source: EventSourceValue
    reason: ConditionRejection
    detail: str


def _name_functions(
    connection: sqlite3.Connection,
) -> dict[EventActionId, EventFunctionAction]:
    """Let each subscription name its function, and return the functions."""

    functions: dict[EventActionId, EventFunctionAction] = {}
    partition = RetiredPartition.EVENT_SUBSCRIPTION
    for record in tuple(released_records(connection, partition)):
        body = json.loads(record.body)
        held = body["subscription"]
        if held.get("action") is None:
            continue
        action = EventFunctionAction.model_validate(held["action"])
        held["action"] = identity = event_action_id(action)
        functions[identity] = action
        rewrite_record(connection, partition, record.key, body)
    return functions


def _occurrences(
    connection: sqlite3.Connection, *, owner: ContextId, through: LogPosition
) -> Iterator[EventOccurrence]:
    subscriptions = {
        record.subscription.subscription_id: record
        for record in retired_payloads(
            connection, RetiredPartition.EVENT_SUBSCRIPTION, EventSubscriptionRecord
        )
    }
    selected = carried_command_firings(connection)
    for message_id, name, at, payload in connection.execute(
        "SELECT message_id, name, occurred_at, data_json FROM message_log "
        "WHERE name IN (?, ?) AND seq <= ? ORDER BY seq",
        (str(EVENT_FIRED), str(EVENT_SOURCE_CONDITION_FAILED), through),
    ):
        said = _JSON_OBJECT.validate_json(decode_payload_bytes(payload))
        if name == EVENT_SOURCE_CONDITION_FAILED:
            arrival = _Refused.model_validate(said)
            yield EventOccurrence(
                message_id=MessageId(message_id),
                subscription_id=arrival.subscription_id,
                occurred_at=OccurredAt(at),
                source=arrival.source,
                refused=SourceRefusal(reason=arrival.reason, detail=arrival.detail),
            )
            continue
        fired = _Fired.model_validate(said)
        record = subscriptions.get(fired.subscription_id)
        occurrence = EventOccurrence(
            message_id=MessageId(message_id),
            subscription_id=fired.subscription_id,
            occurred_at=OccurredAt(at),
            source=fired.source,
            action=record.subscription.action
            if record is not None and message_id in selected
            else None,
            command_selected=_command_selected(said),
        )
        yield occurrence.model_copy(
            update={"waits": occurrence.runs_for(record, owner=owner)}
        )


def write_event_occurrences(connection: sqlite3.Connection) -> None:
    """Read the facts of firings once, on the unpublished upgrade copy."""

    root = connection.execute(
        "SELECT scope, owner_id, position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    _, owner, position = root
    functions = _name_functions(connection)
    write_retired(
        connection,
        RetiredPartition.EVENT_ACTION,
        [(key, action, position) for key, action in functions.items()],
    )
    write_retired(
        connection,
        RetiredPartition.EVENT_OCCURRENCE,
        [
            (occurrence.message_id, occurrence, position)
            for occurrence in _occurrences(
                connection, owner=ContextId(owner), through=LogPosition(position)
            )
        ],
    )


__all__ = ["write_event_occurrences"]
