"""Work terminal observations keep exact owner positions across storage upgrade."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from helpers.aging_context import CONTEXT_ID, open_aging_context
from helpers.first_version_store import remove_pending_event_projection
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
    publish_message_log_upgrade,
)
from perdura.infra.persistence.message_log.schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
    read_store_generation,
    validate_existing_store,
)
from perdura.infra.persistence.message_log.work_terminal import (
    first_work_terminal_after_on,
    latest_work_terminal_on,
    read_work_terminal_on,
)
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK, START_WORK
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkPhase, WorkReturn
from perdura.kernel.messaging.message_log import LegacyRuntimeStateDetected
from perdura.primitive.identities import LogPosition, MessageId, WorkItemId

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]


async def test_work_terminal_versions_survive_reopen_and_revision_five_upgrade(
    tmp_path: Path,
) -> None:
    item_id = WorkItemId("retained-work")
    first_id = MessageId("first-completion")
    second_id = MessageId("second-completion")
    async with open_aging_context(tmp_path) as context:
        await context.ask(
            "create",
            CREATE_WORK,
            CreateWorkItem(
                work_item_id=item_id,
                context_id=CONTEXT_ID,
                goal="Return two versions",
                initial_refs=(MessageId("opened"),),
                origin=WorkItemOrigin.AGENT,
                message_id=MessageId("work-created"),
                occurred_at=context.tick(),
            ),
        )
        await context.ask(
            "start",
            START_WORK,
            StartWorkItem(
                work_item_id=item_id,
                message_id=MessageId("first-start"),
                occurred_at=context.tick(),
            ),
        )
        wait_position = context.state.log_position
        await context.ask(
            "complete-first",
            COMPLETE_WORK,
            CompleteWorkItem(
                work_item_id=item_id,
                returned=WorkReturn(value="first"),
                message_id=first_id,
                occurred_at=context.tick(),
            ),
        )
        first_through = context.state.log_position
        await context.ask(
            "reopen",
            START_WORK,
            StartWorkItem(
                work_item_id=item_id,
                message_id=MessageId("second-start"),
                occurred_at=context.tick(),
            ),
        )
        await context.ask(
            "complete-second",
            COMPLETE_WORK,
            CompleteWorkItem(
                work_item_id=item_id,
                returned=WorkReturn(value="second"),
                message_id=second_id,
                occurred_at=context.tick(),
            ),
        )
        final = context.state
        assert final.work.require(item_id).terminal_message_id == second_id

    database = tmp_path / "domain.db"
    with sqlite3.connect(database) as connection:
        first = first_work_terminal_after_on(
            connection,
            context_id=CONTEXT_ID,
            work_item_id=item_id,
            after=wait_position,
            through=final.log_position,
        )
        assert first is not None and first.terminal_message_id == first_id
        assert first.returned == WorkReturn(value="first")
        assert first.phase is WorkPhase.COMPLETED
        second = first_work_terminal_after_on(
            connection,
            context_id=CONTEXT_ID,
            work_item_id=item_id,
            after=first.position,
            through=final.log_position,
        )
        assert second is not None and second.terminal_message_id == second_id
        assert second.returned == WorkReturn(value="second")
        assert (
            latest_work_terminal_on(
                connection,
                context_id=CONTEXT_ID,
                work_item_id=item_id,
                through=first_through,
            )
            == first
        )
        assert (
            read_work_terminal_on(
                connection,
                context_id=CONTEXT_ID,
                work_item_id=item_id,
                terminal_message_id=second_id,
                through=first_through,
            )
            is None
        )
        positioned = {
            MessageId(message_id): LogPosition(position)
            for position, message_id in connection.execute(
                "SELECT seq, message_id FROM message_log WHERE name = 'work.completed'"
            )
        }
        assert (first.position, second.position) == (
            positioned[first_id],
            positioned[second_id],
        )
        raw = connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()
        remove_pending_event_projection(connection)
        connection.execute("PRAGMA user_version = 5")
    assert read_store_generation(database) == 5
    publish_message_log_upgrade(database, plan=plan_message_log_generation(database))
    assert read_store_generation(database) == CURRENT_MESSAGE_LOG_GENERATION
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()
            == raw
        )
        assert (
            read_work_terminal_on(
                connection,
                context_id=CONTEXT_ID,
                work_item_id=item_id,
                terminal_message_id=first_id,
                through=final.log_position,
            )
            == first
        )
        assert (
            read_work_terminal_on(
                connection,
                context_id=CONTEXT_ID,
                work_item_id=item_id,
                terminal_message_id=second_id,
                through=final.log_position,
            )
            == second
        )
    async with open_aging_context(tmp_path, reopen=True) as recovered:
        assert recovered.state.work == final.work
    with sqlite3.connect(database) as connection:
        connection.execute("DROP INDEX idx_work_terminal_item_position")
    with pytest.raises(
        LegacyRuntimeStateDetected, match="work_terminal_projection_schema_mismatch"
    ):
        validate_existing_store(database)
