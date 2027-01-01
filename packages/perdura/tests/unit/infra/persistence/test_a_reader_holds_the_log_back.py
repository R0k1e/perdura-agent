"""A reader that keeps the log from starting over fails no committed Command."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from perdura.abi.execution.python_value import PythonValueId
from perdura.abi.plugin.resource import ResourceDigest
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.context.settings_commands import CONTEXT_SETTINGS_CHANGED
from perdura.kernel.context.value_commands import (
    ADOPT_VALUES,
    VALUES_ADOPTED,
    ValuesAdopted,
)
from perdura.kernel.context.value_index import StoredValue, ValueKind
from perdura.kernel.messaging.message_tombstone import MessageTombstone
from perdura.kernel.messaging.row_commands import row_command
from perdura.primitive.identities import LogPosition, MessageId, OccurredAt

pytestmark = pytest.mark.anyio

_VALUE = StoredValue(
    kind=ValueKind.PYTHON_VALUE,
    python_value_id=PythonValueId("b" * 64),
    digest=ResourceDigest("a" * 64),
)


async def _tells(store: ContextStore, name: str, *, forgets: str | None = None) -> None:
    """Commit a fact that may replace another."""

    def told(tx: ContextTransaction, data: ValuesAdopted) -> None:
        tx.fact(
            MessageId(name), VALUES_ADOPTED, data, at=OccurredAt(1.0), source=SOURCE
        )
        if forgets is not None:
            tx.tombstones.append(
                MessageTombstone(
                    message_id=MessageId(forgets),
                    replaced_name=CONTEXT_SETTINGS_CHANGED,
                    name=VALUES_ADOPTED,
                    data=data,
                )
            )

    await store.run(
        {ADOPT_VALUES: row_command(ValuesAdopted, told)},
        ADOPT_VALUES,
        ValuesAdopted(context_id=CONTEXT, values=(_VALUE,)),
        command_id=name,
    )


async def test_a_reader_that_holds_the_log_back_fails_no_committed_command(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    log = path.with_name("domain.db-wal")
    store = await open_context_store(path)
    with closing(sqlite3.connect(path)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM message_log").fetchone()
        await _tells(store, "forgets", forgets="step-1")
        assert await store.log.high_water() == LogPosition(2)
        assert log.stat().st_size > 0

    # The next commit takes the replaced text out of the log.
    await _tells(store, "told")
    assert log.stat().st_size == 0
    await store.log.close()
