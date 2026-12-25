"""A schedule is found by its identity without reading the others."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import open_context_store
from helpers.conversation_rows import CONVERSATION_ROWS
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.rows_read import record_rows_read
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    FireEventTimer,
    FireOrdinal,
    SubscriptionId,
    TimerEverySource,
)
from perdura.kernel.context.events.commands import derive_event_schedule_id
from perdura.kernel.context.rows import SCHEDULE
from perdura.primitive.identities import MessageId, OccurredAt


@pytest.mark.parametrize("waiting", (2, 40))
async def test_a_firing_reads_its_own_schedule_however_many_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waiting: int
) -> None:
    seen = record_rows_read(monkeypatch)
    database = tmp_path / "domain.db"
    store = await open_context_store(database, *CONVERSATION_ROWS)
    for number in range(waiting):
        await register(store, f"watch-{number}", TimerEverySource(seconds=10))
    before = seen.of(database, SCHEDULE)

    await store.run(
        EVENT_COMMANDS,
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=derive_event_schedule_id(
                SubscriptionId(f"watch-{waiting - 1}"), FireOrdinal(1)
            ),
            fired_at=OccurredAt(30.0),
            schedule_message_id=MessageId("schedule-fired"),
            event_message_id=MessageId("fired"),
            next_schedule_message_id=MessageId("next"),
        ),
        command_id="fire",
    )

    assert seen.of(database, SCHEDULE) - before == 1
    await store.log.close()
