"""The upgrade turns each stored result body into a value-index entry."""

from __future__ import annotations

import sqlite3
from hashlib import sha256
from pathlib import Path

from perdura.infra.persistence.message_log.record_payload import (
    pack_record_payload,
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.released_upgrade.retired import stored_under
from perdura.infra.persistence.message_log.released_upgrade.value_index import (
    index_values,
)
from perdura.kernel.context.partitions.value import CONTEXT_VALUE
from perdura.kernel.context.value_index import ResultBodyValue, value_record_key
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.primitive.json import canonical_json

_DIGEST = "a" * 64


def _store(path: Path, scope: str) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE actor_state_root (singleton INTEGER, scope TEXT, "
        "owner_id TEXT, position INTEGER);"
        "CREATE TABLE actor_state_record (partition TEXT, record_key TEXT, "
        "ordinal INTEGER, payload_json, payload_sha256 TEXT, "
        "last_changed_position INTEGER);"
    )
    connection.execute(
        "INSERT INTO actor_state_root VALUES (1, ?, 'owner', 1)", (scope,)
    )
    payload = canonical_json({"sha256": _DIGEST, "size": 4096})
    connection.executemany(
        "INSERT INTO actor_state_record VALUES (?, ?, ?, ?, ?, 1)",
        [
            (
                stored_under(CONTEXT_VALUE),
                str(actor_state_record_key(_DIGEST)),
                3,
                pack_record_payload(payload),
                sha256(payload.encode()).hexdigest(),
            ),
        ],
    )
    return connection


def test_a_stored_result_body_becomes_a_result_body_entry(tmp_path: Path) -> None:
    connection = _store(tmp_path / "context.db", "context")

    index_values(connection)

    ((key, ordinal, payload, digest),) = connection.execute(
        "SELECT record_key, ordinal, payload_json, payload_sha256 "
        "FROM actor_state_record"
    ).fetchall()
    entry = ResultBodyValue(digest=_DIGEST, size=4096)
    assert key == str(value_record_key(entry))
    assert ordinal == 3
    text = unpack_record_payload(payload)
    assert CONTEXT_VALUE.payload_adapter.validate_json(text) == entry
    assert digest == sha256(text.encode()).hexdigest()
    connection.close()


def test_an_instance_store_is_left_as_it_was(tmp_path: Path) -> None:
    connection = _store(tmp_path / "instance.db", "instance")
    before = connection.execute("SELECT * FROM actor_state_record").fetchall()

    index_values(connection)

    assert connection.execute("SELECT * FROM actor_state_record").fetchall() == before
    connection.close()


def test_an_index_entry_already_in_place_is_kept(tmp_path: Path) -> None:
    connection = _store(tmp_path / "context.db", "context")
    index_values(connection)
    before = connection.execute("SELECT * FROM actor_state_record").fetchall()

    index_values(connection)

    assert connection.execute("SELECT * FROM actor_state_record").fetchall() == before
    connection.close()
