"""Every end of a WorkItem stays readable after the item is taken up again."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.row_commands import commit
from perdura.infra.persistence.message_log.work_terminal import (
    first_work_terminal_after_on,
    latest_work_terminal_on,
    read_work_terminal_on,
)
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK, START_WORK
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkReturn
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


async def test_a_delegator_reads_each_end_in_order(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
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
    now = await store.read(lambda rows: rows.position)

    with closing(sqlite3.connect(path)) as connection:

        def after(position: LogPosition):
            return first_work_terminal_after_on(
                connection,
                context_id=CONTEXT,
                work_item_id=_ITEM,
                after=position,
                through=now,
            )

        first = after(LogPosition(0))
        assert first is not None and first.returned == WorkReturn(value="first")
        second = after(first.position)
        assert second is not None and second.returned == WorkReturn(value="second")
        assert after(second.position) is None
        assert second == latest_work_terminal_on(
            connection, context_id=CONTEXT, work_item_id=_ITEM, through=now
        )
        assert first == read_work_terminal_on(
            connection,
            context_id=CONTEXT,
            work_item_id=_ITEM,
            terminal_message_id=MessageId("first"),
            through=now,
        )
        with pytest.raises(ValueError, match="a position its Context reached"):
            latest_work_terminal_on(
                connection,
                context_id=CONTEXT,
                work_item_id=_ITEM,
                through=LogPosition(now + 1),
            )
