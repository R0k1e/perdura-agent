"""A released store's deliveries, after the upgrade: none is sent a second time."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.persistence.message_log.payload_bytes import encode_payload_bytes
from perdura.infra.persistence.message_log.record_payload import pack_record_payload
from perdura.infra.persistence.message_log.released_upgrade.retired import (
    captured_payload,
)
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    record_key,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INPUT, OPERATION, SCHEDULE
from perdura.kernel.delivery.send_rows import ended_send, open_sends
from perdura.kernel.delivery.sends import Send, send_of
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import RootModel

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.no_dashboard_release_input,
    pytest.mark.contract_family("runtime.storage"),
]

_RELEASED = (
    Path(__file__).parents[3] / "fixtures/persisted/released_step_work_1/two_steps"
)
_REFUSED = {
    "category": "transport_unavailable",
    "detail": "connection refused",
    "possibly_delivered": False,
}
_LOST = {
    "category": "timeout",
    "detail": "no answer in time",
    "possibly_delivered": True,
}
_RECEIPT = {
    "receipt_id": "receipt-1",
    "refused_recipients": [],
    "im_conversation_id": "chat-9",
}


def _delivery(name: str, phase: str, **facts: object) -> dict[str, Any]:
    return {
        "abandon_reason": None,
        "active_attempt": None,
        "completed_attempts": 0,
        "delivery_id": f"delivery-{name}",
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


_DELIVERIES = (
    _delivery("pending", "pending"),
    _delivery("waiting", "retry_wait", completed_attempts=2, last_error=_REFUSED),
    _delivery("repeated", "retry_wait", completed_attempts=1, last_error=_LOST),
    _delivery("attempting", "attempting", active_attempt=1),
    _delivery(
        "attempting-again",
        "attempting",
        active_attempt=2,
        completed_attempts=1,
        last_error=_REFUSED,
    ),
    _delivery(
        "delivered", "succeeded", completed_attempts=1, provider_receipt=_RECEIPT
    ),
    _delivery(
        "refused",
        "abandoned",
        completed_attempts=3,
        last_error=_REFUSED,
        abandon_reason="attempts_exhausted",
    ),
    _delivery(
        "lost",
        "abandoned",
        completed_attempts=1,
        last_error=_LOST,
        abandon_reason="outcome_unknown",
    ),
)


def _log(connection: sqlite3.Connection) -> None:
    """The facts the released build logged for these deliveries."""

    ends = {"succeeded": "succeeded", "abandoned": "abandoned"}
    for item in _DELIVERIES:
        delivery_id = item["delivery_id"]
        for stage in ("requested", ends.get(item["phase"])):
            if stage is None:
                continue
            message_id = (
                f"notice-{delivery_id.removeprefix('delivery-')}"
                if stage != "requested"
                else f"requested-{delivery_id}"
            )
            connection.execute(
                "INSERT INTO message_log (command_id, command_name, "
                "command_fingerprint, batch_index, batch_size, message_id, name, "
                "source, occurred_at, reply_to, caused_by, schema_version, data_json) "
                "SELECT ?, command_name, command_fingerprint, 0, 1, ?, ?, source, "
                "occurred_at + 1, NULL, NULL, 1, ? FROM message_log ORDER BY seq DESC "
                "LIMIT 1",
                (
                    f"command-{message_id}",
                    message_id,
                    f"communication.delivery_{stage}",
                    encode_payload_bytes(json.dumps({"delivery_id": delivery_id})),
                ),
            )
    connection.execute(
        "UPDATE actor_state_root SET position = (SELECT max(seq) FROM message_log)"
    )


def _store(
    connection: sqlite3.Connection, partition: str, records: dict[str, dict[str, Any]]
) -> None:
    connection.execute(
        "INSERT INTO actor_state_partition VALUES (?, 0, 1) "
        "ON CONFLICT (partition) DO NOTHING",
        (partition,),
    )
    for name, record in records.items():
        (held,) = connection.execute(
            "SELECT count(*) FROM actor_state_record WHERE partition = ?", (partition,)
        ).fetchone()
        text, digest = captured_payload(RootModel[dict[str, Any]](record))
        connection.execute(
            "INSERT INTO actor_state_record VALUES (?, ?, ?, ?, ?, 1)",
            (
                partition,
                record_key(name),
                held,
                pack_record_payload(text),
                digest,
            ),
        )
        connection.execute(
            "UPDATE actor_state_partition SET record_count = ? WHERE partition = ?",
            (held + 1, partition),
        )


@dataclass(frozen=True)
class _Upgraded:
    """The rows of the upgraded Context store."""

    store: Path
    context_id: ContextId

    def read[AnswerT](self, question: Callable[[ContextRows], AnswerT]) -> AnswerT:
        return read_context_rows(self.store, self.context_id, question)


async def _upgraded(tmp_path: Path) -> _Upgraded:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", root)
    (store,) = (root / "contexts").glob("*/domain.db")
    with sqlite3.connect(store) as connection:
        (owner,) = connection.execute(
            "SELECT owner_id FROM actor_state_root"
        ).fetchone()
        _log(connection)
        _store(
            connection,
            "context.delivery",
            {item["delivery_id"]: item for item in _DELIVERIES},
        )
        _store(
            connection,
            "context.schedule",
            {
                "retry-1": {
                    "schedule_id": "retry-1",
                    "purpose": "delivery_retry",
                    "due_at": 4_000_000_000.0,
                    "target": {
                        "kind": "delivery_retry",
                        "delivery_id": "delivery-waiting",
                        "next_attempt": 3,
                    },
                    "phase": "pending",
                }
            },
        )
        notice = {
            "message_id": "notice-refused",
            "schema_version": 1,
            "meta": MessageMeta(
                id=MessageId("notice-refused"),
                name="communication.delivery_abandoned",
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("delivery"),
                ),
                at=OccurredAt(1.0),
            ).model_dump(mode="json"),
            "payload": {
                "delivery_id": "delivery-refused",
                "message_id": "message-refused",
                "reason": "attempts_exhausted",
                "error": _REFUSED,
                "subject": None,
            },
        }
        _store(connection, "context.run_inbox_frame", {"notice-refused": notice})
        _store(
            connection,
            "context.conversation_input",
            {
                "notice-refused": {
                    "message_id": "notice-refused",
                    "source_context_id": owner,
                    "source_message_id": "notice-refused",
                    "position": 1,
                    "assigned_run_id": None,
                }
            },
        )
    await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", store)
    )
    return _Upgraded(store, ContextId(owner))


def _named(rows: ContextRows) -> dict[str, Send]:
    return {
        str(send.operation.operation_id).removeprefix("delivery-"): send
        for operation in rows.all(OPERATION)
        if (send := send_of(operation)) is not None
    }


async def test_only_what_certainly_was_not_sent_is_still_to_send(
    tmp_path: Path,
) -> None:
    upgraded = await _upgraded(tmp_path)

    waiting = {
        str(send.operation.operation_id): send for send in upgraded.read(open_sends)
    }
    assert set(waiting) == {"delivery-pending", "delivery-waiting"}
    assert {send.operation.phase for send in waiting.values()} == {
        OperationPhase.REQUEST_COMMITTED
    }
    again = waiting["delivery-waiting"].delivery
    assert (again.attempts, again.next_attempt_at) == (2, 4_000_000_000.0)
    assert waiting["delivery-pending"].delivery.next_attempt_at is None
    pending = str(waiting["delivery-pending"].operation.operation_id)
    assert upgraded.read(lambda rows: rows.get(OPERATION, pending))
    assert not upgraded.read(lambda rows: rows.all(SCHEDULE))


async def test_the_requests_and_ends_name_the_messages_of_the_log(
    tmp_path: Path,
) -> None:
    named = (await _upgraded(tmp_path)).read(_named)

    assert named["pending"].operation.request_message_id == "requested-delivery-pending"
    assert named["refused"].operation.terminal_message_id == "notice-refused"
    assert named["delivered"].operation.terminal_message_id == "notice-delivered"


async def test_each_ended_delivery_keeps_its_end(tmp_path: Path) -> None:
    named = (await _upgraded(tmp_path)).read(_named)

    assert {name: send.operation.outcome for name, send in named.items()} == {
        "pending": None,
        "waiting": None,
        "repeated": OperationOutcome.OUTCOME_UNKNOWN,
        "attempting": OperationOutcome.OUTCOME_UNKNOWN,
        "attempting-again": OperationOutcome.OUTCOME_UNKNOWN,
        "delivered": OperationOutcome.SUCCEEDED,
        "refused": OperationOutcome.FAILED,
        "lost": OperationOutcome.OUTCOME_UNKNOWN,
    }
    receipt = named["delivered"].receipt
    assert receipt is not None
    assert receipt.model_dump(mode="json") == _RECEIPT
    for name in ("repeated", "attempting", "attempting-again", "lost"):
        error = named[name].error
        assert error is not None
        assert error.possibly_delivered, name


async def test_the_sender_has_one_unread_notice_for_each_unknown_send(
    tmp_path: Path,
) -> None:
    upgraded = await _upgraded(tmp_path)

    told = upgraded.read(
        lambda rows: [
            (
                str(send.operation.operation_id).removeprefix("delivery-"),
                entry.claimed_by is not None,
            )
            for entry in rows.all(INPUT)
            if (send := ended_send(rows, entry.name, entry.body)) is not None
        ]
    )
    assert sorted(told) == [
        ("attempting", False),
        ("attempting-again", False),
        ("refused", False),
        ("repeated", False),
    ]
