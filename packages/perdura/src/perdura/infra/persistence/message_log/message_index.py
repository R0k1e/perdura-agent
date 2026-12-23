"""The rebuildable index of a Context's Message records.

Each Message record of a Context store has one `message_index` row, written in
the same transaction as the record. The row holds what Message queries select
on, so no query reads a Message body in SQL and the bodies rest packed like any
other record. An interaction request's row names the order of the response
that answers it (`answered_by_ordinal`), so the open requests of a Context are
one indexed read. The table is derived from the Message partition alone:
`rebuild_message_index_on` writes it again from the records.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence

from .record_payload import unpack_record_payload

MESSAGE_PARTITION_NAME = "context.message"
MESSAGE_INDEX_TABLE = "message_index"
MESSAGE_INDEX_TABLE_SQL = """
CREATE TABLE message_index (
    ordinal INTEGER PRIMARY KEY CHECK (ordinal >= 0),
    record_key TEXT NOT NULL UNIQUE,
    message_id TEXT NOT NULL UNIQUE,
    channel_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    sender_endpoint_id TEXT NOT NULL,
    reply_to TEXT,
    occurred_at REAL NOT NULL,
    addressing TEXT NOT NULL,
    alert INTEGER NOT NULL,
    has_attachments INTEGER NOT NULL,
    intent TEXT,
    waits_for_decision INTEGER,
    goal_epoch INTEGER,
    answered_by_policy INTEGER,
    request_context_id TEXT,
    request_run_id TEXT,
    answered_by_ordinal INTEGER
)
"""
MESSAGE_INDEX_INDEX_SQL: dict[str, str] = {
    "idx_message_index_channel": (
        "CREATE INDEX idx_message_index_channel ON message_index (channel_id, ordinal)"
    ),
    "idx_message_index_reply": (
        "CREATE INDEX idx_message_index_reply ON message_index (reply_to, ordinal) "
        "WHERE reply_to IS NOT NULL"
    ),
    "idx_message_index_request": (
        "CREATE INDEX idx_message_index_request ON message_index "
        "(channel_id, ordinal) WHERE kind = 'interaction_request'"
    ),
}

_REQUEST = "interaction_request"
_RESPONSE = "interaction_response"
_ROW_UPSERT = (
    "INSERT INTO message_index (ordinal, record_key, message_id, channel_id, kind, "
    "sender_endpoint_id, reply_to, occurred_at, addressing, alert, has_attachments, "
    "intent, waits_for_decision, goal_epoch, answered_by_policy, request_context_id, "
    "request_run_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(ordinal) DO UPDATE SET record_key = excluded.record_key, "
    "message_id = excluded.message_id, channel_id = excluded.channel_id, "
    "kind = excluded.kind, sender_endpoint_id = excluded.sender_endpoint_id, "
    "reply_to = excluded.reply_to, occurred_at = excluded.occurred_at, "
    "addressing = excluded.addressing, alert = excluded.alert, "
    "has_attachments = excluded.has_attachments, intent = excluded.intent, "
    "waits_for_decision = excluded.waits_for_decision, "
    "goal_epoch = excluded.goal_epoch, "
    "answered_by_policy = excluded.answered_by_policy, "
    "request_context_id = excluded.request_context_id, "
    "request_run_id = excluded.request_run_id"
)
_ANSWER = (
    "UPDATE message_index SET answered_by_ordinal = ? "
    "WHERE message_id = ? AND kind = 'interaction_request' "
    "AND answered_by_ordinal IS NULL"
)

type IndexRow = tuple[object, ...]


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _flag(value: object) -> int | None:
    return None if value is None else int(bool(value))


def message_index_row(ordinal: int, record_key: str, payload_json: str) -> IndexRow:
    """The index row of one Message record, from its canonical payload."""

    payload = json.loads(payload_json)
    if not isinstance(payload, dict):
        raise ValueError("A Message record payload is a JSON object")
    content = payload.get("content")
    if not isinstance(content, dict):
        raise ValueError("A Message record has no content object")
    kind = content.get("kind")
    if not isinstance(kind, str):
        raise ValueError("A Message record has no content kind")
    intent: str | None = None
    waits: int | None = None
    epoch: int | None = None
    by_policy: int | None = None
    request_context: str | None = None
    request_run: str | None = None
    if kind == _REQUEST:
        request = content.get("request")
        if isinstance(request, dict):
            intent = _text(request.get("intent"))
            if intent == "approval":
                waits = _flag(request.get("waits_for_decision", True))
                goal_epoch = request.get("goal_epoch")
                epoch = goal_epoch if isinstance(goal_epoch, int) else None
        request_context = _text(content.get("context_id"))
        request_run = _text(content.get("run_id"))
    elif kind == _RESPONSE:
        response = content.get("response")
        if isinstance(response, dict):
            intent = _text(response.get("intent"))
        by_policy = _flag(content.get("answered_by_policy", False))
    attachments = payload.get("attachments")
    occurred_at = payload.get("occurred_at")
    if not isinstance(occurred_at, int | float):
        raise ValueError("A Message record has no occurrence time")
    return (
        ordinal,
        record_key,
        str(payload["message_id"]),
        str(payload["channel_id"]),
        kind,
        str(payload["sender_endpoint_id"]),
        _text(payload.get("reply_to")),
        float(occurred_at),
        _text(payload.get("addressing")) or "directed",
        int(bool(payload.get("alert", False))),
        int(isinstance(attachments, list) and len(attachments) > 0),
        intent,
        waits,
        epoch,
        by_policy,
        request_context,
        request_run,
    )


def write_message_index_on(
    connection: sqlite3.Connection,
    rows: Sequence[IndexRow],
    deleted_keys: Iterable[str] = (),
) -> None:
    """Index written or removed Message records, in their commit's transaction.

    A response written with its request, or after it, records its order on
    the request it answers.
    """

    deleted = tuple(deleted_keys)
    if deleted:
        connection.executemany(
            "DELETE FROM message_index WHERE record_key = ?",
            ((key,) for key in deleted),
        )
    if not rows:
        return
    connection.executemany(_ROW_UPSERT, rows)
    connection.executemany(
        _ANSWER,
        (
            (row[0], row[6])
            for row in sorted(rows, key=lambda item: int(str(item[0])))
            if row[4] == _RESPONSE and row[6] is not None
        ),
    )


def create_message_index_on(connection: sqlite3.Connection) -> None:
    connection.execute(MESSAGE_INDEX_TABLE_SQL)
    for statement in MESSAGE_INDEX_INDEX_SQL.values():
        connection.execute(statement)


def rebuild_message_index_on(
    connection: sqlite3.Connection, partition: str = MESSAGE_PARTITION_NAME
) -> None:
    """Write the index of every stored Message record again, from the records.

    An upgrade step that runs before the partition took its current name
    passes the name the records are stored under.
    """

    connection.execute("DROP TABLE IF EXISTS message_index")
    create_message_index_on(connection)
    rows = [
        message_index_row(int(ordinal), str(key), unpack_record_payload(payload))
        for ordinal, key, payload in connection.execute(
            "SELECT ordinal, record_key, payload_json FROM actor_state_record "
            "WHERE partition = ? ORDER BY ordinal",
            (partition,),
        )
    ]
    write_message_index_on(connection, rows)


__all__ = [
    "MESSAGE_INDEX_INDEX_SQL",
    "MESSAGE_INDEX_TABLE",
    "MESSAGE_INDEX_TABLE_SQL",
    "MESSAGE_PARTITION_NAME",
    "create_message_index_on",
    "message_index_row",
    "rebuild_message_index_on",
    "write_message_index_on",
]
