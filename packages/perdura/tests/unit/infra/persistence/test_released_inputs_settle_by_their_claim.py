"""The upgrade settles a released input by the claim the stored JSON names.

An input whose Run became an Inference that succeeded moves to its settled
form; one whose Inference goes on stays live. A claim the released build could
not record is refused by its kind.
"""

from __future__ import annotations

import json
import sqlite3
from hashlib import sha256

import pytest
from perdura.infra.persistence.message_log.released_upgrade.settled_inbox import (
    settle_inbox,
)
from perdura.primitive.json import canonical_json


def _store() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE actor_state_root (singleton INTEGER, scope TEXT, "
        "owner_id TEXT, position INTEGER);"
        "CREATE TABLE actor_state_partition (partition TEXT, record_count INTEGER, "
        "last_changed_position INTEGER);"
        "CREATE TABLE actor_state_record (partition TEXT, record_key TEXT, "
        "ordinal INTEGER, payload_json TEXT, payload_sha256 TEXT, "
        "last_changed_position INTEGER);"
        "INSERT INTO actor_state_root VALUES (1, 'context', 'ctx', 9);"
    )
    return connection


def _put(
    connection: sqlite3.Connection,
    partition: str,
    records: list[tuple[str, dict[str, object]]],
) -> None:
    connection.execute(
        "INSERT INTO actor_state_partition VALUES (?, ?, 9)", (partition, len(records))
    )
    for ordinal, (key, body) in enumerate(records):
        text = canonical_json(body)
        connection.execute(
            "INSERT INTO actor_state_record VALUES (?, ?, ?, ?, ?, ?)",
            (
                partition,
                key,
                ordinal,
                text,
                sha256(text.encode()).hexdigest(),
                ordinal + 1,
            ),
        )


def _admission(run_id: str, phase: str) -> dict[str, object]:
    return {
        "origin": {"operation_id": f"op-{run_id}", "run_id": run_id},
        "lifecycle": {"phase": phase},
    }


def _input(message_id: str, claim: dict[str, str] | None) -> dict[str, object]:
    entry: dict[str, object] = {
        "message_id": message_id,
        "source_context_id": "ctx",
        "source_message_id": f"src-{message_id}",
        "frame": {"meta": {"name": "communication.message_posted"}},
    }
    if claim is not None:
        entry["claimed_by"] = claim
    return entry


def _keys(connection: sqlite3.Connection, partition: str) -> dict[str, dict]:
    return {
        str(key): json.loads(body)
        for key, body in connection.execute(
            "SELECT record_key, payload_json FROM actor_state_record "
            "WHERE partition = ? ORDER BY ordinal",
            (partition,),
        )
    }


def test_an_input_settles_with_the_inference_its_run_became() -> None:
    connection = _store()
    _put(
        connection,
        "context.inference_admission",
        [
            ("op-ended", _admission("ended", "succeeded")),
            ("op-going", _admission("going", "queued")),
        ],
    )
    _put(
        connection,
        "context.inbox_entry",
        [
            ("read", _input("read", {"kind": "run", "consumer_id": "ended"})),
            ("held", _input("held", {"kind": "run", "consumer_id": "going"})),
            ("gone", _input("gone", {"kind": "run", "consumer_id": "unknown"})),
            ("open", _input("open", None)),
        ],
    )

    settle_inbox(connection)

    live = _keys(connection, "context.inbox_entry")
    settled = _keys(connection, "context.inbox_settled")
    assert list(live) == ["held", "open"]
    assert live["held"]["claimed_by"] == {
        "kind": "inference",
        "consumer_id": "op-going",
    }
    assert [key.split("\0")[0] for key in settled] == ["read", "gone"]
    assert settled["read\0ctx\0src-read\0communication.message_posted"][
        "claimed_by"
    ] == {"kind": "inference", "consumer_id": "op-ended"}


def test_a_claim_a_released_build_could_not_record_is_refused() -> None:
    connection = _store()
    _put(
        connection,
        "context.inbox_entry",
        [("x", _input("x", {"kind": "code", "consumer_id": "op"}))],
    )

    with pytest.raises(ValueError, match="'code'"):
        settle_inbox(connection)
