"""The upgrade merges Instance objects and leaves other stores as they were."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from perdura.infra.persistence.message_log.released_upgrade.instance_merge import (
    merge_instance_objects,
)


def _store(path: Path, scope: str, partitions: tuple[str, ...]) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE actor_state_root (singleton INTEGER, scope TEXT, "
        "root_sha256 TEXT);"
        "CREATE TABLE actor_state_partition (partition TEXT, record_count INTEGER, "
        "last_changed_position INTEGER);"
        "CREATE TABLE actor_state_record (partition TEXT, record_key TEXT, "
        "ordinal INTEGER, payload_json TEXT, payload_sha256 TEXT);"
    )
    connection.execute(
        "INSERT INTO actor_state_root VALUES (1, ?, ?)", (scope, "0" * 64)
    )
    for partition in partitions:
        connection.execute(
            "INSERT INTO actor_state_partition VALUES (?, 1, 4)", (partition,)
        )
        connection.execute(
            "INSERT INTO actor_state_record VALUES (?, ?, 0, '{}', ?)",
            (partition, "settings\0singleton", "a" * 64),
        )
    return connection


_QUERIES = (
    "SELECT * FROM actor_state_root",
    "SELECT * FROM actor_state_partition ORDER BY partition",
    "SELECT * FROM actor_state_record ORDER BY partition, record_key",
)


def _contents(connection: sqlite3.Connection) -> tuple[list[tuple[object, ...]], ...]:
    return tuple(connection.execute(query).fetchall() for query in _QUERIES)


@pytest.mark.parametrize(
    ("scope", "partitions"),
    [
        pytest.param(
            "instance",
            (
                "instance.connection",
                "instance.directory",
                "instance.plugin",
                "instance.resource",
                "instance.settings",
            ),
            id="an-instance-store-already-merged",
        ),
        pytest.param("context", ("instance.setup",), id="a-context-store"),
    ],
)
def test_a_store_the_merge_does_not_concern_is_left_as_it_was(
    tmp_path: Path, scope: str, partitions: tuple[str, ...]
) -> None:
    connection = _store(tmp_path / "domain.db", scope, partitions)
    before = _contents(connection)

    merge_instance_objects(connection)

    assert _contents(connection) == before
    connection.close()
