"""Every end of a WorkItem stays readable after the item is taken up again."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_store import (
    CONTEXT,
    ContextStore,
    open_context_store,
    reopen_context_store,
)
from helpers.row_commands import commit
from perdura.kernel.context.rows import WORK_ITEM, WORK_TERMINAL
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK, START_WORK
from perdura.kernel.context.work.end_rows import last_end, next_end, read_end
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkReturn
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    WorkItemId,
)

_ITEM = WorkItemId("log")


def _completes(name: str, at: float) -> CompleteWorkItem:
    return CompleteWorkItem(
        work_item_id=_ITEM,
        returned=WorkReturn(value=name),
        message_id=MessageId(name),
        occurred_at=OccurredAt(at),
    )


async def _ended_twice(path: Path) -> ContextStore:
    """An item that was completed, taken up again and completed once more."""

    store = await open_context_store(path)
    steps = (
        (
            CREATE_WORK,
            CreateWorkItem(
                work_item_id=_ITEM,
                context_id=CONTEXT,
                goal="Log the entries",
                initial_refs=(),
                origin=WorkItemOrigin.AGENT,
                message_id=MessageId("created"),
                occurred_at=OccurredAt(1.0),
            ),
        ),
        (COMPLETE_WORK, _completes("first", 2.0)),
        (
            START_WORK,
            StartWorkItem(
                work_item_id=_ITEM,
                message_id=MessageId("again"),
                occurred_at=OccurredAt(3.0),
            ),
        ),
        (COMPLETE_WORK, _completes("second", 4.0)),
    )
    for number, (name, data) in enumerate(steps):
        await commit(store, WORK_COMMANDS, name, data, command_id=f"work-{number}")
    return store


async def test_a_delegator_reads_each_end_in_order(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    await (await _ended_twice(path)).log.close()
    # A restored copy is as good as the store: no end lies anywhere else.
    restored = tmp_path / "restored.db"
    with (
        closing(sqlite3.connect(path)) as source,
        closing(sqlite3.connect(restored)) as copy,
    ):
        source.backup(copy)
    store = await reopen_context_store(restored)

    async def after(position: LogPosition) -> WorkTerminal | None:
        return await store.read(lambda rows: next_end(rows, _ITEM, after=position))

    first = await after(LogPosition(0))
    assert first is not None and first.returned == WorkReturn(value="first")
    second = await after(first.position)
    assert second is not None and second.returned == WorkReturn(value="second")
    assert await after(second.position) is None
    assert second == await store.read(lambda rows: last_end(rows, _ITEM))
    assert first == await store.read(
        lambda rows: read_end(rows, _ITEM, MessageId("first"))
    )
    with pytest.raises(ValueError, match="belongs to another WorkItem"):
        await store.read(
            lambda rows: read_end(rows, WorkItemId("other"), MessageId("first"))
        )
    await store.log.close()


async def test_a_returned_value_is_stored_once(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    store = await _ended_twice(path)
    rows = await store.everything()
    records = (await store.log.read_history(after=LogPosition(0), limit=50)).records
    await store.log.close()

    holding = [
        kind
        for kind, held in rows.items()
        for row in held
        if '"value":"first"' in row.model_dump_json()
    ]
    assert holding == [WORK_TERMINAL.name]
    assert not any('"value": "first"' in json.dumps(record.data) for record in records)


async def test_a_damaged_end_is_reported_with_its_place(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    store = await _ended_twice(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        changed = connection.execute(
            "UPDATE object SET body = X'7b7d' WHERE kind = ? AND key = 'first'",
            (WORK_TERMINAL.name,),
        )
        assert changed.rowcount == 1

    with pytest.raises(StoredRowInvalid, match="kind='work_terminal' key='first'"):
        await store.read(lambda rows: next_end(rows, _ITEM, after=LogPosition(0)))
    # The other end, the item and the record of the damaged end still read.
    second = await store.read(lambda rows: last_end(rows, _ITEM))
    assert second is not None and second.returned == WorkReturn(value="second")
    page = await store.log.read_history(after=LogPosition(0), limit=50)
    named = {record.message_id: record.named for record in page.records if record.named}
    await store.log.close()
    assert set(named) == {"created", "first", "second"}
    assert named[MessageId("created")].kind == WORK_ITEM.name
    assert "differs from its checksum" in str(named[MessageId("first")].unreadable)
    whole = named[MessageId("second")]
    assert (whole.kind, whole.unreadable) == (WORK_TERMINAL.name, None)
    assert isinstance(whole.stored, dict)
    assert whole.stored["returned"] == {"value": "second"}
