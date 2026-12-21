"""Bounded reads of the owning Context's atomically indexed Work terminals."""

from __future__ import annotations

import sqlite3
from hashlib import sha256

from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.messaging.payload_digest import structure_digest
from perdura.primitive.identities import ContextId, LogPosition, MessageId, WorkItemId
from perdura.primitive.json import canonical_json

WORK_TERMINAL_TABLE = "work_terminal"
WORK_TERMINAL_TABLE_SQL = """
CREATE TABLE work_terminal (
    position INTEGER PRIMARY KEY CHECK (position > 0),
    work_item_id TEXT NOT NULL CHECK (length(work_item_id) > 0),
    terminal_message_id TEXT NOT NULL UNIQUE CHECK (length(terminal_message_id) > 0),
    structure_digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL CHECK (
        length(payload_sha256) = 64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*'
    )
)
"""
WORK_TERMINAL_INDEX = "idx_work_terminal_item_position"
WORK_TERMINAL_INDEX_SQL = """
CREATE INDEX idx_work_terminal_item_position ON work_terminal(work_item_id, position)
"""

_STRUCTURE = structure_digest(WorkTerminal)


def write_work_terminal_on(
    connection: sqlite3.Connection, terminal: WorkTerminal
) -> None:
    payload = canonical_json(terminal.model_dump(mode="json"))
    connection.execute(
        "INSERT INTO work_terminal "
        "(position, work_item_id, terminal_message_id, structure_digest, payload_json, payload_sha256) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            terminal.position,
            terminal.work_item_id,
            terminal.terminal_message_id,
            _STRUCTURE,
            payload,
            sha256(payload.encode("utf-8")).hexdigest(),
        ),
    )


def _require_owner(
    connection: sqlite3.Connection, context_id: ContextId, through: LogPosition
) -> None:
    root = connection.execute(
        "SELECT scope, owner_id, position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if (
        root is None
        or root[0] != "context"
        or root[1] != context_id
        or root[2] < through
    ):
        raise ValueError("Work terminal read requires its observed Context owner")


def _decode(
    row: tuple[int, str, str, str, str, str] | None,
    context_id: ContextId,
    work_item_id: WorkItemId,
) -> WorkTerminal | None:
    if row is None:
        return None
    position, item_id, message_id, structure, payload, digest = row
    if structure != _STRUCTURE or sha256(payload.encode("utf-8")).hexdigest() != digest:
        raise ValueError("Work terminal projection payload is invalid")
    terminal = WorkTerminal.model_validate_json(payload)
    if (
        terminal.context_id != context_id
        or terminal.work_item_id != work_item_id
        or terminal.work_item_id != item_id
        or terminal.terminal_message_id != message_id
        or terminal.position != position
    ):
        raise ValueError("Work terminal projection identity differs from its index")
    return terminal


def first_work_terminal_after_on(
    connection: sqlite3.Connection,
    *,
    context_id: ContextId,
    work_item_id: WorkItemId,
    after: LogPosition,
    through: LogPosition,
) -> WorkTerminal | None:
    _require_owner(connection, context_id, through)
    row = connection.execute(
        "SELECT position, work_item_id, terminal_message_id, structure_digest, "
        "payload_json, payload_sha256 FROM work_terminal "
        "WHERE work_item_id = ? AND position > ? AND position <= ? "
        "ORDER BY position LIMIT 1",
        (work_item_id, after, through),
    ).fetchone()
    return _decode(row, context_id, work_item_id)


def read_work_terminal_on(
    connection: sqlite3.Connection,
    *,
    context_id: ContextId,
    work_item_id: WorkItemId,
    terminal_message_id: MessageId,
    through: LogPosition,
) -> WorkTerminal | None:
    _require_owner(connection, context_id, through)
    row = connection.execute(
        "SELECT position, work_item_id, terminal_message_id, structure_digest, "
        "payload_json, payload_sha256 FROM work_terminal "
        "WHERE terminal_message_id = ? AND position <= ?",
        (terminal_message_id, through),
    ).fetchone()
    return _decode(row, context_id, work_item_id)


def latest_work_terminal_on(
    connection: sqlite3.Connection,
    *,
    context_id: ContextId,
    work_item_id: WorkItemId,
    through: LogPosition,
) -> WorkTerminal | None:
    """Read a retained item's actual terminal when its old record lacks that id."""
    _require_owner(connection, context_id, through)
    row = connection.execute(
        "SELECT position, work_item_id, terminal_message_id, structure_digest, "
        "payload_json, payload_sha256 FROM work_terminal "
        "WHERE work_item_id = ? AND position <= ? ORDER BY position DESC LIMIT 1",
        (work_item_id, through),
    ).fetchone()
    return _decode(row, context_id, work_item_id)
