"""A released store's upgrade indexes every end of its WorkItems where it stands."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.payload_bytes import (
    decode_payload_bytes,
    encode_payload_bytes,
)
from perdura.infra.persistence.message_log.released_upgrade import (
    RELEASED_UPGRADE_TRANSFORMS,
)
from perdura.infra.persistence.message_log.released_upgrade.context_rows import (
    write_context_rows,
)
from perdura.infra.persistence.message_log.schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
    read_store_generation,
)
from perdura.kernel.context.rows import WORK_TERMINAL
from perdura.kernel.context.work.end_rows import (
    ends_of,
    last_end,
    next_end,
    read_end,
)
from perdura.kernel.context.work.records import (
    WorkPhase,
    WorkReturn,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import LogPosition, MessageId, WorkItemId

_RELEASED = Path(__file__).parents[3] / "fixtures/persisted/released_step_work_1"


def _ends(store: Path) -> list[tuple[int, str, float, WorkItemId, WorkReturn | None]]:
    """The facts that end a WorkItem, as the log states them."""

    with closing(sqlite3.connect(store)) as connection:
        ends = []
        for position, message_id, at, payload in connection.execute(
            "SELECT seq, message_id, occurred_at, data_json FROM message_log "
            "WHERE name = 'work.completed' ORDER BY seq"
        ):
            fact = json.loads(decode_payload_bytes(payload))
            returned = fact.get("returned")
            ends.append(
                (
                    position,
                    message_id,
                    at,
                    WorkItemId(fact["work_item_id"]),
                    None if returned is None else WorkReturn.model_validate(returned),
                )
            )
        return ends


def _rows(connection: sqlite3.Connection) -> RowReader:
    """The rows an upgraded store holds."""

    return RowReader(SQLiteRows(connection, LogPosition(0)))


async def _upgrade(root: Path) -> tuple[Path, ...]:
    contexts = tuple(sorted((root / "contexts").glob("*/domain.db")))
    report = await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *contexts)
    )
    assert report.not_upgraded == ()
    return contexts


@pytest.mark.parametrize(
    ("scenario", "ended"), [("children_told", 3), ("child_published", 1)]
)
async def test_the_ends_a_released_store_holds_stay_readable(
    tmp_path: Path, scenario: str, ended: int
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root, symlinks=True)
    stated = {store: _ends(store) for store in (root / "contexts").glob("*/domain.db")}
    assert sum(len(ends) for ends in stated.values()) == ended

    for store in await _upgrade(root):
        assert read_store_generation(store) == CURRENT_MESSAGE_LOG_GENERATION
        with closing(sqlite3.connect(store)) as connection:
            rows = _rows(connection)
            for position, message_id, at, item, returned in stated[store]:
                end = next_end(rows, item, after=LogPosition(0))
                assert end is not None
                assert (end.position, end.terminal_message_id, end.occurred_at) == (
                    position,
                    message_id,
                    at,
                )
                assert end.phase is WorkPhase.COMPLETED
                assert end.returned == returned
                assert end == read_end(rows, item, MessageId(message_id))
            assert len(rows.all(WORK_TERMINAL)) == len(stated[store])


def _append(
    connection: sqlite3.Connection, identity: str, name: str, payload: bytes
) -> int:
    """Commit one more fact, framed as the one that ended the WorkItem."""

    connection.execute("CREATE TEMP TABLE fact AS SELECT * FROM message_log LIMIT 0")
    connection.execute(
        "INSERT INTO fact SELECT * FROM message_log WHERE name = 'work.completed' "
        "ORDER BY seq LIMIT 1"
    )
    connection.execute(
        "UPDATE fact SET seq = (SELECT max(seq) + 1 FROM message_log), "
        "message_id = ?, command_id = ?, batch_index = 0, batch_size = 1, name = ?, "
        "data_json = ?",
        (identity, identity, name, payload),
    )
    connection.execute("INSERT INTO message_log SELECT * FROM fact")
    ((position,),) = connection.execute("SELECT seq FROM fact").fetchall()
    connection.execute("DROP TABLE fact")
    connection.execute("UPDATE actor_state_root SET position = ?", (position,))
    return int(position)


def test_each_end_of_a_released_item_that_was_taken_up_again_is_kept(
    tmp_path: Path,
) -> None:
    released = next(
        store
        for store in sorted(_RELEASED.glob("children_told/instance/contexts/*/*.db"))
        if _ends_read_only(store, tmp_path)
    )
    copy = tmp_path / "again.db"
    shutil.copy(released, copy)
    ((first, first_id, _at, item, _returned),) = _ends(copy)
    with closing(sqlite3.connect(copy)) as connection:
        for transform in RELEASED_UPGRADE_TRANSFORMS:
            if transform is write_context_rows:
                break
            transform(connection)
        ((payload,),) = connection.execute(
            "SELECT data_json FROM message_log WHERE message_id = ?", (first_id,)
        ).fetchall()
        second = _append(connection, "second", "work.completed", payload)
        # A released cancel can say no more than which item it ended, and why.
        bare = json.dumps({"work_item_id": item, "reason": "policy"})
        third = _append(
            connection, "cancelled", "work.cancelled", encode_payload_bytes(bare)
        )
        write_context_rows(connection)

        rows = _rows(connection)
        ends = ends_of(rows, item)
        latest = last_end(rows, item)

    assert [end.position for end in ends] == [first, second, third]
    assert ends[0].terminal_message_id == first_id
    assert ends[1].returned == ends[0].returned
    assert ends[2].phase is WorkPhase.CANCELLED
    assert ends[2].cancellation is WorkCancellationOutcome.ABANDONED
    assert latest == ends[2]


def _ends_read_only(store: Path, tmp_path: Path) -> bool:
    copy = tmp_path / "looked-at.db"
    shutil.copy(store, copy)
    return bool(_ends(copy))
