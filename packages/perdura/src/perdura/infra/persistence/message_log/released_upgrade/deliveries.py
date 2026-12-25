"""Turn the delivery records of a released store into the Operations of its sends.

A send that may have reached a person is never made again, and one that
certainly has not is made once, after the first start. An attempt the released
Host was cut off in, and one it would have repeated although it may have
arrived, ends here as unknown: the end is appended to the log and is one unread
input of the sender, which wakes nothing by itself.

The Operation keeps the delivery's id, so receipts, card presses and replies
still resolve through it. What a released build recorded for the Dashboard goes:
the stored Message is what the Dashboard shows. The circuit breakers and retry
schedules go too. A breaker refused sends for half a minute, which the start
outlasts, and a send that waited for its next attempt keeps the time of it.

The stored JSON is read through the shapes below, which are those of releases
0.1.0 to 0.1.4, and never through a model of the running product.
"""

from __future__ import annotations

import heapq
import json
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from enum import StrEnum, unique
from hashlib import sha256
from typing import Literal, NamedTuple

from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import CommandId, LogPosition
from perdura.primitive.json import canonical_json
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from ..payload_bytes import decode_payload_bytes, encode_payload_bytes
from .stored_records import (
    ReleasedOwner,
    StoredJson,
    add_partition,
    delete_records,
    drop_partition,
    record_key,
    released_owner,
    released_records,
    rewrite_record,
)

_DELIVERIES = "context.delivery"
_BREAKERS = "context.delivery_circuit"
_SCHEDULES = "context.schedule"
_INPUTS = "context.inbox_entry"
_SETTLED_INPUTS = "context.inbox_settled"
# Every Operation in the order it was asked for, and the ones still open again.
_OPERATIONS = "context.operation"
_CURRENT_OPERATIONS = "context.current_operation"

_REQUESTED = "communication.delivery_requested"
_DELIVERED = "communication.delivery_succeeded"
_ABANDONED = "communication.delivery_abandoned"
_CUT_OFF = "the process stopped while this provider attempt was in flight"
_JSON = TypeAdapter(dict[str, JsonValue])


class _Read(BaseModel):
    model_config = ConfigDict(frozen=True)


class _Failure(_Read):
    category: str
    detail: str
    possibly_delivered: bool = False


class _Target(_Read):
    provider: str | None = None


@unique
class _DeliveryPhase(StrEnum):
    PENDING = "pending"
    ATTEMPTING = "attempting"
    RETRY_WAIT = "retry_wait"
    SUCCEEDED = "succeeded"
    ABANDONED = "abandoned"


class _Delivery(_Read):
    delivery_id: str
    message_id: str
    endpoint_id: str
    provider_target: _Target
    phase: _DeliveryPhase
    completed_attempts: int = 0
    active_attempt: int | None = None
    provider_receipt: dict[str, JsonValue] | None = None
    last_error: _Failure | None = None
    failure_read: bool = False

    @property
    def attempts(self) -> int:
        return self.active_attempt or self.completed_attempts

    @property
    def may_have_arrived(self) -> bool:
        return self.last_error is not None and self.last_error.possibly_delivered

    @property
    def interrupted(self) -> bool:
        """Whether the released Host was in, or would repeat, an unclear attempt."""

        return self.phase is _DeliveryPhase.ATTEMPTING or (
            self.phase is _DeliveryPhase.RETRY_WAIT and self.may_have_arrived
        )


class _RetryTarget(_Read):
    delivery_id: str


class _Schedule(_Read):
    purpose: str
    phase: str
    due_at: float


class _Retry(_Schedule):
    target: _RetryTarget


class _Greeting(_Read):
    message_id: str
    channel_id: str


@unique
class _HandleKind(StrEnum):
    IM_ACTIVATION = "im_activation"


class _ActivationIdentity(_Read):
    kind: Literal[_HandleKind.IM_ACTIVATION]
    name: str
    delivery: _Greeting | None = None


class _ActivationArguments(_Read):
    identity: _ActivationIdentity


class _ActivationRequest(_Read):
    arguments: _ActivationArguments


class _Activation(_Read):
    operation_id: str
    request: _ActivationRequest


class _Asked(_Read):
    request_message_id: str


class _Meta(_Read):
    name: str


class _Frame(_Read):
    meta: _Meta
    payload: JsonValue


class _Input(_Read):
    message_id: str
    source_context_id: str
    source_message_id: str
    frame: _Frame


class _Fact(NamedTuple):
    message_id: str
    at: float
    position: int


class _Send(NamedTuple):
    """One Operation, and where the log asked for it."""

    asked: int
    operation: dict[str, JsonValue]


def convert_deliveries(connection: sqlite3.Connection) -> None:
    """Replace the delivery partitions of a Context by the Operations of its sends.

    It runs on the Inbox the conversion built and before anything drops the
    Handle identity of an old activation, which names its greeting.
    """

    owner = released_owner(connection)
    if owner is None or owner.scope != "context":
        return
    due = _take_retry_times(connection)
    sends = tuple(_sends(connection, owner, due))
    drop_partition(connection, _DELIVERIES)
    drop_partition(connection, _BREAKERS)
    if not sends:
        return
    by_id = {str(send.operation["operation_id"]): send.operation for send in sends}
    for partition in (_INPUTS, _SETTLED_INPUTS):
        _restate_notices(connection, partition, by_id)
    _end_interrupted(connection, owner, by_id.values())
    _add_operations(connection, sends)


def _sends(
    connection: sqlite3.Connection, owner: ReleasedOwner, due: Mapping[str, float]
) -> Iterator[_Send]:
    facts = _facts(connection)
    greeted = _greeted_activations(connection)
    for record in tuple(released_records(connection, _DELIVERIES)):
        delivery = _Delivery.model_validate_json(record.body)
        if delivery.provider_target.provider == "dashboard":
            continue
        requested = _fact(facts, _REQUESTED, delivery)
        yield _Send(
            asked=requested.position,
            operation={
                "operation_id": delivery.delivery_id,
                "context_id": owner.owner_id,
                "run_id": None,
                "host_handle_source_operation_id": None,
                "origin": {"kind": "message", "message_id": delivery.message_id},
                "request": {
                    "name": "message.deliver",
                    "arguments": {},
                    "result_authority": "runtime",
                },
                "request_message_id": requested.message_id,
                "requested_at": requested.at,
                "deadline_at": None,
                **_stage(facts, delivery),
                "delivery": {
                    "endpoint_id": delivery.endpoint_id,
                    "provider_target": record.fields["provider_target"],
                    "attempts": delivery.attempts,
                    "next_attempt_at": due.get(delivery.delivery_id)
                    if delivery.phase is _DeliveryPhase.RETRY_WAIT
                    and not delivery.interrupted
                    else None,
                    "last_error": record.fields["last_error"],
                    "failure_read": delivery.failure_read,
                    "activation": greeted.get(delivery.message_id),
                },
            },
        )


def _stage(
    facts: Mapping[tuple[str, str], _Fact], delivery: _Delivery
) -> dict[str, JsonValue]:
    """How far the send got; an interrupted one is ended by its own fact later."""

    if delivery.interrupted:
        return {"phase": "executing"}
    if delivery.phase in (_DeliveryPhase.PENDING, _DeliveryPhase.RETRY_WAIT):
        return {"phase": "request_committed"}
    if delivery.phase is _DeliveryPhase.SUCCEEDED:
        ended = _fact(facts, _DELIVERED, delivery)
        outcome: dict[str, JsonValue] = {
            "outcome": "succeeded",
            "result": {"value": delivery.provider_receipt},
        }
    else:
        if delivery.last_error is None:
            raise ValueError(
                "An abandoned delivery states no failure; "
                f"delivery_id={delivery.delivery_id!r}"
            )
        ended = _fact(facts, _ABANDONED, delivery)
        outcome = {
            "outcome": "outcome_unknown" if delivery.may_have_arrived else "failed",
            "error": _recorded(delivery.last_error),
        }
    return {
        "phase": "settled",
        **outcome,
        "terminal_message_id": ended.message_id,
        "terminal_at": ended.at,
    }


def _recorded(failure: _Failure) -> dict[str, JsonValue]:
    """A provider failure as the error an Operation ends with."""

    return {
        "category": "external",
        "code": failure.category,
        "developer": {"summary": failure.detail},
        "agent_sentence": failure.detail,
        "expected": True,
        "details": failure.model_dump(mode="json"),
    }


def _greeted_activations(
    connection: sqlite3.Connection,
) -> dict[str, dict[str, JsonValue]]:
    """The newest activation of an IM account for each Message that greets it."""

    greeted: dict[str, dict[str, JsonValue]] = {}
    for record in released_records(connection, _OPERATIONS):
        try:
            activation = _Activation.model_validate_json(record.body)
        except ValidationError:
            continue  # Another call: only an activation has this identity.
        identity = activation.request.arguments.identity
        if identity.delivery is not None:
            greeted[identity.delivery.message_id] = {
                "operation_id": activation.operation_id,
                "profile_name": identity.name,
                "channel_id": identity.delivery.channel_id,
            }
    return greeted


def _facts(connection: sqlite3.Connection) -> dict[tuple[str, str], _Fact]:
    """The logged request and end of each delivery, by its name and delivery."""

    return {
        (
            str(name),
            str(_JSON.validate_json(decode_payload_bytes(payload))["delivery_id"]),
        ): _Fact(str(message_id), float(at), int(position))
        for name, message_id, at, position, payload in connection.execute(
            "SELECT name, message_id, occurred_at, seq, data_json FROM message_log "
            "WHERE name IN (?, ?, ?)",
            (_REQUESTED, _DELIVERED, _ABANDONED),
        )
    }


def _fact(
    facts: Mapping[tuple[str, str], _Fact], name: str, delivery: _Delivery
) -> _Fact:
    fact = facts.get((name, delivery.delivery_id))
    if fact is None:
        raise ValueError(
            "The log does not state what a stored delivery says of itself; "
            f"name={name!r} delivery_id={delivery.delivery_id!r}"
        )
    return fact


def _take_retry_times(connection: sqlite3.Connection) -> dict[str, float]:
    """Remove the retry schedules, keeping the time of each that has not fired."""

    due: dict[str, float] = {}
    retries: list[str] = []
    for record in released_records(connection, _SCHEDULES):
        if _Schedule.model_validate_json(record.body).purpose != "delivery_retry":
            continue
        retries.append(record.key)
        retry = _Retry.model_validate_json(record.body)
        if retry.phase == "pending":
            due[retry.target.delivery_id] = retry.due_at
    delete_records(connection, _SCHEDULES, retries)
    return due


def _restate_notices(
    connection: sqlite3.Connection,
    partition: str,
    operations: Mapping[str, Mapping[str, JsonValue]],
) -> None:
    """Name each stored notice after the end of the Operation it told of."""

    for record in tuple(released_records(connection, partition)):
        entry = _Input.model_validate_json(record.body)
        if entry.frame.meta.name not in (_DELIVERED, _ABANDONED):
            continue
        payload = _JSON.validate_python(entry.frame.payload)
        operation = operations.get(str(payload["delivery_id"]))
        if operation is None:
            continue
        name = f"syscall.{operation['outcome']}"
        fields = record.fields
        frame = _JSON.validate_python(fields["frame"])
        meta = _JSON.validate_python(frame["meta"])
        rewrite_record(
            connection,
            partition,
            record.key,
            {
                **fields,
                "frame": {
                    **frame,
                    "schema_version": int(
                        context_message_version(parse_message_name(name))
                    ),
                    "meta": {**meta, "name": name},
                    "payload": _ending(operation),
                },
            },
            new_key=record_key(
                entry.message_id, entry.source_context_id, entry.source_message_id, name
            )
            if partition == _SETTLED_INPUTS
            else None,
        )


def _ending(operation: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """What the terminal fact of an Operation says."""

    said = "result" if operation["outcome"] == "succeeded" else "error"
    return {"operation_id": operation["operation_id"], said: operation[said]}


def _end_interrupted(
    connection: sqlite3.Connection,
    owner: ReleasedOwner,
    operations: Iterable[dict[str, JsonValue]],
) -> None:
    """End each interrupted send as unknown, and tell its sender once."""

    (at,) = connection.execute(
        "SELECT coalesce(max(occurred_at), 0) FROM message_log"
    ).fetchone()
    notices: list[tuple[str, StoredJson]] = []
    for operation in operations:
        if operation["phase"] != "executing":
            continue
        delivery = _JSON.validate_python(operation["delivery"])
        last = delivery["last_error"]
        # An attempt that never ended follows, at most, one that certainly failed.
        failure = None if last is None else _Failure.model_validate(last)
        if failure is None or not failure.possibly_delivered:
            failure = _Failure(
                category="transport_unavailable",
                detail=_CUT_OFF,
                possibly_delivered=True,
            )
        command_id = CommandId(
            f"syscall:{operation['operation_id']}:released-delivery-outcome-unknown"
        )
        message_id = str(derive_message_id(command_id, 0))
        operation |= {
            "phase": "settled",
            "outcome": "outcome_unknown",
            "error": _recorded(failure),
            "terminal_message_id": message_id,
            "terminal_at": at,
        }
        position, frame = _append_end(connection, command_id, operation)
        notices.append(
            (
                record_key(message_id),
                {
                    "message_id": message_id,
                    "position": position,
                    "source_context_id": owner.owner_id,
                    "source_message_id": message_id,
                    "frame": dict(frame),
                },
            )
        )
    if not notices:
        return
    # The current state is the state after the appended facts.
    connection.execute(
        "UPDATE actor_state_root SET position = (SELECT max(seq) FROM message_log)"
    )
    held = [
        (record.key, record.fields) for record in released_records(connection, _INPUTS)
    ]
    drop_partition(connection, _INPUTS)
    add_partition(connection, _INPUTS, [*held, *notices], changed=_position(connection))


def _append_end(
    connection: sqlite3.Connection,
    command_id: CommandId,
    operation: Mapping[str, JsonValue],
) -> tuple[int, StoredJson]:
    """Append the unknown end of one send; its position and Inbox frame."""

    name = "syscall.outcome_unknown"
    version = int(context_message_version(parse_message_name(name)))
    source: StoredJson = {
        "kind": "runtime",
        "component_id": "actor:syscall",
        "content_authority": "runtime",
    }
    payload = _ending(operation)
    message_id, at = operation["terminal_message_id"], operation["terminal_at"]
    asked = operation["request_message_id"]
    command = "syscall.record_outcome_unknown"
    # Nobody sends this Command again, so its fingerprint only has to be its own.
    fingerprint = sha256(
        canonical_json({"name": command, "data": payload}).encode("utf-8")
    ).hexdigest()
    position = connection.execute(
        "INSERT INTO message_log (command_id, command_name, command_fingerprint, "
        "batch_index, batch_size, message_id, name, source, occurred_at, reply_to, "
        "caused_by, schema_version, data_json) "
        "VALUES (?, ?, ?, 0, 1, ?, ?, ?, ?, NULL, ?, ?, ?)",
        (
            command_id,
            command,
            fingerprint,
            message_id,
            name,
            json.dumps(source, separators=(",", ":")),
            at,
            asked,
            version,
            encode_payload_bytes(canonical_json(payload)),
        ),
    ).lastrowid
    if position is None:
        raise RuntimeError("SQLite gave no position to an appended fact")
    return position, {
        "message_id": message_id,
        "schema_version": version,
        "meta": {
            "id": message_id,
            "name": name,
            "source": dict(source),
            "at": at,
            "caused_by": asked,
        },
        "payload": payload,
    }


def _add_operations(connection: sqlite3.Connection, sends: Iterable[_Send]) -> None:
    """Put the sends among the other Operations, in the order all were asked for.

    A reader takes the Operation put last for the newest one. The deliveries lie
    in the order of their ids, so the log says when each was asked for.
    """

    asked = {
        str(message_id): int(position)
        for message_id, position in connection.execute(
            "SELECT message_id, seq FROM message_log WHERE name = 'syscall.requested'"
        )
    }
    held: list[tuple[int, str, StoredJson]] = []
    last = 0
    for record in released_records(connection, _OPERATIONS):
        request = _Asked.model_validate_json(record.body).request_message_id
        last = max(last, asked.get(request, last))
        held.append((last, record.key, record.fields))
    ordered = sorted(sends, key=lambda send: send.asked)
    added = [
        (send.asked, record_key(str(send.operation["operation_id"])), send.operation)
        for send in ordered
    ]
    everything = [
        (key, body)
        for _asked, key, body in heapq.merge(held, added, key=lambda item: item[0])
    ]
    # A Message reads its send after the end too, so each send stays current.
    current = {
        record.key: record.fields
        for record in released_records(connection, _CURRENT_OPERATIONS)
    } | {key: body for _asked, key, body in added}
    position = _position(connection)
    for partition, records in (
        (_OPERATIONS, everything),
        # Its readers expect these in the same order.
        (
            _CURRENT_OPERATIONS,
            [(key, current[key]) for key, _body in everything if key in current],
        ),
    ):
        drop_partition(connection, partition)
        add_partition(connection, partition, records, changed=position)


def _position(connection: sqlite3.Connection) -> LogPosition:
    (position,) = connection.execute("SELECT position FROM actor_state_root").fetchone()
    return LogPosition(position)


__all__ = ["convert_deliveries"]
