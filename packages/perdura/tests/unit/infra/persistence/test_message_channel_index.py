"""A Context store indexes its Messages by Channel and order, new or upgraded.

The index reads each Message record's JSON text, so Message records rest as
text; the 5->6 upgrade unpacks any packed one before it builds the index.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from helpers.aging_context import open_aging_context
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
    publish_message_log_upgrade,
)
from perdura.infra.persistence.message_log.held_messages import (
    MESSAGE_CHANNEL_INDEX,
    MESSAGE_CHANNEL_INDEX_SQL,
    MESSAGE_PARTITION,
)
from perdura.infra.persistence.message_log.record_payload import (
    pack_record_payload,
)
from perdura.infra.persistence.message_log.revision6.message_index import (
    index_context_messages,
)

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

_HELD_STEPS = (
    Path(__file__).parents[3]
    / "fixtures"
    / "persisted"
    / "context_step_history_1"
    / "held_steps"
    / "domain.db"
)
_LARGE = '{"channel_id":"channel-1","body":"' + "abcdefgh" * 400 + '"}'


def _index_sql(database: Path) -> str | None:
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
            (MESSAGE_CHANNEL_INDEX,),
        ).fetchone()
    return None if row is None else row[0]


def test_a_message_record_rests_as_text_however_large() -> None:
    assert isinstance(pack_record_payload(_LARGE), bytes)
    assert pack_record_payload(_LARGE, partition=MESSAGE_PARTITION) == _LARGE


async def test_a_new_context_store_has_the_index(tmp_path: Path) -> None:
    async with open_aging_context(tmp_path):
        pass
    assert _index_sql(tmp_path / "domain.db") == MESSAGE_CHANNEL_INDEX_SQL


def test_the_upgrade_indexes_a_revision_five_store(tmp_path: Path) -> None:
    database = tmp_path / "domain.db"
    shutil.copyfile(_HELD_STEPS, database)
    assert _index_sql(database) is None

    publish_message_log_upgrade(database, plan=plan_message_log_generation(database))

    assert _index_sql(database) == MESSAGE_CHANNEL_INDEX_SQL


def test_indexing_unpacks_packed_message_records(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "store.db")
    connection.executescript(
        "CREATE TABLE actor_state_root (singleton INTEGER, scope TEXT);"
        "INSERT INTO actor_state_root VALUES (1, 'context');"
        "CREATE TABLE actor_state_record (partition TEXT, record_key TEXT, "
        "ordinal INTEGER, payload_json);"
    )
    packed = pack_record_payload(_LARGE)
    connection.executemany(
        "INSERT INTO actor_state_record VALUES (?, ?, ?, ?)",
        [
            (MESSAGE_PARTITION.value, "m1", 0, packed),
            ("context.other", "o1", 0, packed),
        ],
    )

    index_context_messages(connection)

    assert connection.execute(
        "SELECT partition, typeof(payload_json) FROM actor_state_record "
        "ORDER BY partition"
    ).fetchall() == [
        (MESSAGE_PARTITION.value, "text"),
        ("context.other", "blob"),
    ]
    plan = connection.execute(
        "EXPLAIN QUERY PLAN SELECT ordinal FROM actor_state_record "
        "WHERE partition = 'context.communication_message' "
        "AND json_extract(payload_json, '$.channel_id') = ? "
        "ORDER BY ordinal DESC LIMIT 20",
        ("channel-1",),
    ).fetchall()
    assert any(MESSAGE_CHANNEL_INDEX in str(row) for row in plan)
    connection.close()
