"""A released store's deliveries become its sends: none is made a second time."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.payload_bytes import (
    decode_payload_bytes,
    encode_payload_bytes,
)
from perdura.infra.persistence.message_log.released_upgrade import (
    RELEASED_UPGRADE_TRANSFORMS,
)
from perdura.infra.persistence.message_log.released_upgrade.deliveries import (
    convert_deliveries,
)
from perdura.infra.persistence.message_log.released_upgrade.object_tables import (
    create_object_tables,
)
from perdura.infra.persistence.message_log.released_upgrade.request_sources import (
    with_request_source,
)
from perdura.infra.persistence.message_log.released_upgrade.settled_inbox import (
    settle_inbox,
)
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    StoredJson,
    add_partition,
    record_key,
    released_owner,
    released_partitions,
    released_records,
)
from perdura.kernel.context.rows import INPUT, OPERATION, ContextTransaction
from perdura.kernel.delivery.models import OutboundDelivery
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.outbound_rows import delivered_message, latest_activation
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.messages import SyscallEnded
from perdura.primitive.identities import ChannelId, EndpointId, LogPosition
from pydantic import JsonValue

_STEPS = Path(__file__).parents[3] / "fixtures/persisted/released_step_work_1"
_RELEASED = tuple(sorted(_STEPS.glob("*/instance/contexts/*/domain.db")))
_DUE = 4_000_000_000.0
_REFUSED: StoredJson = {
    "category": "transport_unavailable",
    "detail": "connection refused",
    "possibly_delivered": False,
}
_LOST: StoredJson = {
    "category": "timeout",
    "detail": "no answer in time",
    "possibly_delivered": True,
}


def _delivery(name: str, phase: str, **facts: JsonValue) -> StoredJson:
    """One record as releases 0.1.0 to 0.1.4 stored it."""

    return {
        "abandon_reason": None,
        "active_attempt": None,
        "completed_attempts": 0,
        "delivery_id": name,
        "endpoint_id": "im:slack:work:thread",
        "last_error": None,
        "message_id": f"message-{name}",
        "phase": phase,
        "provider_receipt": None,
        "provider_target": {
            "binding": {"kind": "host_control"},
            "chat_id": "thread",
            "kind": "im",
            "profile_id": None,
            "profile_owner": None,
            "provider": "slack",
            "setup_person": "",
        },
        **facts,
    }


# In the order their Messages were posted, which is not the order of their ids.
_DELIVERIES = (
    _delivery(
        "z-delivered",
        "succeeded",
        completed_attempts=1,
        provider_receipt={
            "receipt_id": "receipt-1",
            "refused_recipients": [],
            "im_conversation_id": "chat-9",
        },
    ),
    _delivery(
        "y-refused",
        "abandoned",
        completed_attempts=3,
        last_error=dict(_REFUSED),
        abandon_reason="exhausted",
        failure_read=True,
    ),
    _delivery(
        "x-lost",
        "abandoned",
        completed_attempts=1,
        last_error=dict(_LOST),
        abandon_reason="outcome_unknown",
    ),
    _delivery("pending", "pending"),
    _delivery("waiting", "retry_wait", completed_attempts=2, last_error=dict(_REFUSED)),
    _delivery("repeated", "retry_wait", completed_attempts=1, last_error=dict(_LOST)),
    _delivery("attempting", "attempting", active_attempt=1),
    _delivery(
        "attempting-again",
        "attempting",
        active_attempt=2,
        completed_attempts=1,
        last_error=dict(_REFUSED),
    ),
)
_ENDS = {"succeeded": "succeeded", "abandoned": "abandoned"}


def _before_the_deliveries(store: Path, tmp_path: Path) -> sqlite3.Connection:
    """A copy of a released store as the earlier transforms leave it."""

    shutil.copytree(store.parents[2], tmp_path / "instance", symlinks=True)
    connection = sqlite3.connect(
        tmp_path / "instance" / store.relative_to(store.parents[2])
    )
    for transform in RELEASED_UPGRADE_TRANSFORMS:
        if transform is settle_inbox:
            break
        transform(connection)
    return connection


def _log(connection: sqlite3.Connection, name: str, delivery_id: str) -> None:
    identity = f"{name}-{delivery_id}"
    connection.execute(
        "INSERT INTO message_log (command_id, command_name, command_fingerprint, "
        "batch_index, batch_size, message_id, name, source, occurred_at, reply_to, "
        "caused_by, schema_version, data_json) "
        "SELECT ?, command_name, command_fingerprint, 0, 1, ?, ?, source, "
        "occurred_at + 1, NULL, NULL, 1, ? FROM message_log ORDER BY seq DESC LIMIT 1",
        (
            identity,
            identity,
            f"communication.delivery_{name}",
            encode_payload_bytes(json.dumps({"delivery_id": delivery_id})),
        ),
    )
    connection.execute(
        "UPDATE actor_state_root SET position = (SELECT max(seq) FROM message_log)"
    )


def _replace(
    connection: sqlite3.Connection,
    partition: str,
    added: list[tuple[str, StoredJson]],
) -> None:
    held = [(item.key, item.fields) for item in released_records(connection, partition)]
    connection.execute(
        "DELETE FROM actor_state_record WHERE partition = ?", (partition,)
    )
    connection.execute(
        "DELETE FROM actor_state_partition WHERE partition = ?", (partition,)
    )
    add_partition(connection, partition, [*held, *added], changed=LogPosition(1))


def _activation(connection: sqlite3.Connection, name: str) -> StoredJson:
    """A cancelled activation whose greeting is the Message still to be sent."""

    call = next(iter(released_records(connection, "context.operation"))).fields
    request = call["request"]
    assert isinstance(request, dict)
    return {
        **call,
        "operation_id": name,
        "request_message_id": f"asked-{name}",
        "request": {
            **request,
            "arguments": {
                "identity": {
                    "kind": "im_activation",
                    "activation_id": name,
                    "platform": "slack",
                    "name": "work",
                    "delivery": {
                        "channel_id": "channel-7",
                        "session_id": "",
                        "message_id": "message-pending",
                        "setup_person_conversation": True,
                        "setup_person": "U7",
                    },
                }
            },
        },
    }


@pytest.fixture
def released(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A released Context that had a send in every phase when its Host stopped."""

    store = next(item for item in _RELEASED if item.parts[-5] == "two_steps")
    with closing(_before_the_deliveries(store, tmp_path)) as connection:
        for item in _DELIVERIES:
            _log(connection, "requested", str(item["delivery_id"]))
        for item in _DELIVERIES:
            if (end := _ENDS.get(str(item["phase"]))) is not None:
                _log(connection, end, str(item["delivery_id"]))
        _replace(
            connection,
            "context.delivery",
            sorted(
                (record_key(str(item["delivery_id"])), item) for item in _DELIVERIES
            ),
        )
        _replace(
            connection,
            "context.schedule",
            [
                (
                    "retry-1",
                    {
                        "schedule_id": "retry-1",
                        "purpose": "delivery_retry",
                        "due_at": _DUE,
                        "phase": "pending",
                        "target": {
                            "purpose": "delivery_retry",
                            "delivery_id": "waiting",
                            "next_attempt": 3,
                        },
                    },
                )
            ],
        )
        _replace(
            connection,
            "context.operation",
            [
                (record_key(name), _activation(connection, name))
                for name in ("activation-1", "activation-2")
            ],
        )
        owner = released_owner(connection)
        assert owner is not None
        notice = "abandoned-y-refused"
        body = _notice(notice, owner.owner_id)
        _replace(connection, "context.inbox_entry", [(record_key(notice), body)])
        yield connection


def _notice(message_id: str, owner: str) -> StoredJson:
    return {
        "message_id": message_id,
        "position": 1,
        "source_context_id": owner,
        "source_message_id": message_id,
        "frame": {
            "message_id": message_id,
            "schema_version": 1,
            "meta": {
                "id": message_id,
                "name": "communication.delivery_abandoned",
                "source": {
                    "kind": "runtime",
                    "component_id": "delivery",
                    "content_authority": "runtime",
                },
                "at": 1.0,
            },
            "payload": {
                "delivery_id": "y-refused",
                "message_id": "message-y-refused",
                "reason": "exhausted",
                "error": dict(_REFUSED),
                "subject": None,
            },
        },
    }


def _rows(connection: sqlite3.Connection) -> RowReader:
    """The converted Operations and inputs, each put through its row kind."""

    create_object_tables(connection)
    store = SQLiteRows(connection, LogPosition(1))
    tx = ContextTransaction(store, LogPosition(1))
    for partition, kind in (
        ("context.operation", OPERATION),
        ("context.inbox_entry", INPUT),
    ):
        for record in tuple(released_records(connection, partition)):
            stated = record.fields
            if kind is INPUT:
                stated = with_request_source(stated)
            tx.put(kind.adapter.validate_python(stated))
    return RowReader(store)


def _sends(rows: RowReader) -> dict[str, NativeOperationRecord]:
    return {
        str(row.operation_id): row
        for row in rows.all(OPERATION)
        if isinstance(row.origin, MessageOperationOrigin)
    }


def _details(send: NativeOperationRecord) -> OutboundDelivery:
    assert send.delivery is not None
    return send.delivery


def test_only_what_certainly_was_not_sent_is_still_to_send(
    released: sqlite3.Connection,
) -> None:
    convert_deliveries(released)
    open_records = {
        record.key for record in released_records(released, "context.current_operation")
    }
    schedules = tuple(released_records(released, "context.schedule"))
    rows = _rows(released)

    waiting = {
        str(row.operation_id): row
        for row in rows.where(OPERATION, "open", "1")
        if isinstance(row.origin, MessageOperationOrigin)
    }
    assert set(waiting) == {"pending", "waiting"} <= open_records
    assert {row.phase for row in waiting.values()} == {OperationPhase.REQUEST_COMMITTED}
    again = _details(waiting["waiting"])
    assert (again.attempts, again.next_attempt_at) == (2, _DUE)
    assert _details(waiting["pending"]).next_attempt_at is None
    assert not schedules


def test_each_ended_delivery_keeps_its_end(released: sqlite3.Connection) -> None:
    convert_deliveries(released)
    rows = _rows(released)
    sends = _sends(rows)

    assert {name: row.outcome for name, row in sends.items()} == {
        "z-delivered": OperationOutcome.SUCCEEDED,
        "y-refused": OperationOutcome.FAILED,
        "x-lost": OperationOutcome.OUTCOME_UNKNOWN,
        "pending": None,
        "waiting": None,
        "repeated": OperationOutcome.OUTCOME_UNKNOWN,
        "attempting": OperationOutcome.OUTCOME_UNKNOWN,
        "attempting-again": OperationOutcome.OUTCOME_UNKNOWN,
    }
    assert sends["y-refused"].terminal_message_id == "abandoned-y-refused"
    assert sends["y-refused"].request_message_id == "requested-y-refused"
    assert _details(sends["y-refused"]).failure_read
    for name in ("x-lost", "repeated", "attempting", "attempting-again"):
        error = sends[name].error
        assert isinstance(error, SyscallError)
        assert isinstance(error.details, dict)
        assert error.details["possibly_delivered"], name
    assert (
        delivered_message(rows, EndpointId("im:slack:work:thread"), "receipt-1")
        == "message-z-delivered"
    )


def test_sends_stand_in_the_order_their_messages_were_posted(
    released: sqlite3.Connection,
) -> None:
    before = [item.key for item in released_records(released, "context.operation")]

    convert_deliveries(released)

    after = [item.key for item in released_records(released, "context.operation")]
    names = [str(item["delivery_id"]) for item in _DELIVERIES]
    assert [key for key in after if key in names] == names
    assert [key for key in after if key not in names] == before
    current = [
        item.key for item in released_records(released, "context.current_operation")
    ]
    assert current == [key for key in after if key in current]
    assert set(names) <= set(current)


def test_the_sender_has_one_unread_notice_for_each_unknown_end(
    released: sqlite3.Connection,
) -> None:
    inputs = {item.key for item in released_records(released, "context.inbox_entry")}
    (logged,) = released.execute("SELECT max(seq) FROM message_log").fetchone()

    convert_deliveries(released)

    appended = {
        str(message_id): (
            int(seq),
            SyscallEnded.model_validate_json(decode_payload_bytes(payload)),
        )
        for seq, message_id, payload in released.execute(
            "SELECT seq, message_id, data_json FROM message_log WHERE seq > ?",
            (logged,),
        )
    }
    told = {
        str(row.message_id): row
        for row in _rows(released).all(INPUT)
        if str(row.message_id) not in inputs
    }
    assert {message_id: row.position for message_id, row in told.items()} == {
        message_id: seq for message_id, (seq, _) in appended.items()
    }
    assert sorted(str(fact.operation_id) for _, fact in appended.values()) == [
        "attempting",
        "attempting-again",
        "repeated",
    ]
    assert all(row.claimed_by is None and not row.ended for row in told.values())
    owner = released_owner(released)
    assert owner is not None
    assert owner.position == max(seq for seq, _ in appended.values())


def test_a_stored_notice_names_the_end_of_its_send(
    released: sqlite3.Connection,
) -> None:
    convert_deliveries(released)

    (notice,) = [
        row
        for row in _rows(released).all(INPUT)
        if row.message_id == "abandoned-y-refused"
    ]
    assert notice.frame.meta.name == "syscall.failed"
    ended = SyscallEnded.model_validate(notice.frame.payload)
    assert ended.operation_id == "y-refused"


def test_a_greeting_names_the_newest_activation_it_belongs_to(
    released: sqlite3.Connection,
) -> None:
    convert_deliveries(released)

    found = latest_activation(
        _rows(released),
        platform="slack",
        name="work",
        channel_id=ChannelId("channel-7"),
        sender_id="U7",
    )
    assert found is not None
    assert found.operation_id == "activation-2"


@pytest.mark.parametrize("store", _RELEASED, ids=lambda item: item.parts[-5])
def test_a_released_store_keeps_no_delivery_for_the_dashboard(
    store: Path, tmp_path: Path
) -> None:
    with closing(_before_the_deliveries(store, tmp_path)) as connection:
        operations = tuple(released_records(connection, "context.operation"))
        facts = connection.execute("SELECT count(*) FROM message_log").fetchone()

        convert_deliveries(connection)

        assert not {"context.delivery", "context.delivery_circuit"} & (
            released_partitions(connection)
        )
        assert tuple(released_records(connection, "context.operation")) == operations
        assert (
            connection.execute("SELECT count(*) FROM message_log").fetchone() == facts
        )
