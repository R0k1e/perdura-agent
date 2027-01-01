"""A file watch asks when it last told of a path, and reads no other firing."""

from pathlib import Path

import pytest
from helpers.context_store import open_context_store
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.rows_read import record_rows_read
from perdura.abi.plugin.events import (
    RECORD_EXTERNAL_EVENT_FIRE,
    FileChangeKind,
    FileEventSource,
    FileEventValue,
    RecordExternalEventFire,
)
from perdura.infra.runtime.file_event_questions import last_told
from perdura.primitive.identities import MessageId, OccurredAt

_SECOND = 1_000_000_000


async def test_only_the_last_firing_of_each_asked_path_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "domain.db"
    store = await open_context_store(database)
    watches = [
        await register(
            store,
            name,
            FileEventSource(paths=("*.txt",)),
            filesystem_source=prepared_host_watch_source(tmp_path),
        )
        for name in ("watch", "other")
    ]
    for number in range(30):
        at = OccurredAt(20.0 + number)
        # The last of the thirty is told to the other watch alone.
        watch = watches[number == 29]
        await store.run(
            EVENT_COMMANDS,
            RECORD_EXTERNAL_EVENT_FIRE,
            RecordExternalEventFire(
                subscription_id=watch,
                source=FileEventValue(
                    path=f"{number % 3}.txt",
                    change=FileChangeKind.MODIFIED,
                    occurred_at=at,
                ),
                event_message_id=MessageId(f"fired-{number}"),
                occurred_at=at,
            ),
            command_id=f"fire-{number}",
        )

    seen = record_rows_read(monkeypatch)
    told = await store.read(
        lambda rows: last_told(
            rows,
            subscription_id=watches[0],
            paths=("0.txt", "2.txt", "never.txt"),
        )
    )

    assert told == {"0.txt": 47 * _SECOND, "2.txt": 46 * _SECOND}
    assert seen.take(database) == {"event_occurrence": 2}
    await store.log.close()
