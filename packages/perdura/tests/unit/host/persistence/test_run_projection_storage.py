"""The derived Instance table is bounded and cannot resurrect a deleted owner."""

import sqlite3
from contextlib import closing
from hashlib import sha256

import pytest
from perdura.infra.persistence.message_log import projection
from perdura.infra.persistence.message_log.payload_bytes import encode_payload_bytes
from perdura.infra.persistence.message_log.projection import (
    PROJECTION_TABLE_SQL,
    StoredProjection,
    write_projection_on,
)
from perdura.primitive.identities import ContextId, MessageId, RunId


def entry(run_id, payload="measured", incarnation="owner"):
    return StoredProjection(
        context_id=ContextId("context"),
        run_id=RunId(run_id),
        provisioning_message_id=MessageId(incarnation),
        payload_json=payload,
        payload_sha256=sha256(payload.encode()).hexdigest(),
    )


@pytest.fixture
def connection():
    with closing(sqlite3.connect(":memory:")) as database, database:
        database.execute(PROJECTION_TABLE_SQL)
        database.execute(
            "CREATE TABLE message_log (message_id TEXT, name TEXT, data_json BLOB)"
        )
        database.execute(
            "INSERT INTO message_log VALUES ('owner', 'instance.context_provisioning', ?)",
            (encode_payload_bytes('{"context_id":"context"}'),),
        )
        yield database


def retained(connection):
    return connection.execute(
        "SELECT run_id FROM run_projection ORDER BY rowid"
    ).fetchall()


def test_entry_and_byte_limits_and_run_pruning(connection, monkeypatch):
    monkeypatch.setattr(projection, "PROJECTION_ENTRY_CAPACITY", 2)
    run_ids = tuple(RunId(f"run-{i}") for i in range(3))
    for run_id in run_ids:
        write_projection_on(connection, entry(run_id), run_ids)
    assert retained(connection) == [("run-1",), ("run-2",)]
    write_projection_on(connection, entry("run-1"), (RunId("run-1"),))
    assert retained(connection) == [("run-1",)]
    monkeypatch.setattr(projection, "PROJECTION_BYTE_CAPACITY", 10)
    write_projection_on(connection, entry("run-2", "é" * 4), run_ids)
    assert retained(connection) == [("run-2",)]
    write_projection_on(connection, entry("run-2", "é" * 6), run_ids)
    assert retained(connection) == []


def test_tombstone_refuses_late_writes_and_bad_incarnation(connection):
    write_projection_on(
        connection, entry("run", incarnation="other-owner"), (RunId("run"),)
    )
    assert retained(connection) == []
    connection.execute("UPDATE message_log SET name = 'instance.context_tombstone'")
    write_projection_on(connection, entry("run"), (RunId("run"),))
    assert retained(connection) == []
