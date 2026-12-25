"""Every store the released v0.1.4 wrote upgrades in one step and decodes whole.

Each case copies one Instance of `released_step_work_1`, which a v0.1.4 Host
left stopped in one Step-era state, upgrades every store of it with the
registered chain, and reads every row of every store back through its kind.
Every log row of each store stays at its position, and the file holds no free
pages.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from helpers.instance_actor import committed_rows, open_instance_log
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.generation_upgrade import (
    CURRENT_MESSAGE_LOG_GENERATION,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.kernel.context.rows import (
    CONTEXT,
    CONTEXT_KINDS,
    INFERENCE,
    INPUT,
    WORK_ITEM,
)
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import LogPosition

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.no_dashboard_release_input,
    pytest.mark.contract_family("runtime.storage"),
]

_RELEASED = Path(__file__).parents[3] / "fixtures/persisted/released_step_work_1"
_SCENARIOS = sorted(path.name for path in _RELEASED.iterdir() if path.is_dir())


def _revision(store: Path) -> int:
    with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _log(store: Path) -> list[tuple[object, ...]]:
    """Every row of the store's log, as stored."""

    with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
        return connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_a_released_instance_upgrades_and_every_record_decodes(
    tmp_path: Path, scenario: str
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    instance_store = root / "_instance/db/domain.db"
    context_stores = tuple(sorted((root / "contexts").glob("*/domain.db")))
    stores = (instance_store, *context_stores)
    assert {_revision(store) for store in stores} == {1}
    logs = {store: _log(store) for store in stores}

    report = await run_message_log_generation_upgrades(root, stores)

    assert report.not_upgraded == ()
    assert sorted(
        (item.from_generation, item.to_generation) for item in report.upgrades
    ) == [(1, CURRENT_MESSAGE_LOG_GENERATION)] * len(stores)
    log = await open_instance_log(instance_store)
    try:
        instance = await committed_rows(log)
    finally:
        await log.close()
    assert len(instance.contexts.entries) == len(context_stores)
    delivered = False
    for store in stores:
        # Every row stays at its position; only the facts that settle work a
        # stopped Host left open follow them.
        assert _log(store)[: len(logs[store])] == logs[store]
        with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert connection.execute("PRAGMA freelist_count").fetchone() == (0,)
    for store in context_stores:
        assert _revision(store) == CURRENT_MESSAGE_LOG_GENERATION
        with _rows(store) as rows:
            # Reading a row checks it against the model of its kind.
            held = {kind.name: rows.all(kind) for kind in CONTEXT_KINDS}
        assert len(held[CONTEXT.name]) == 1
        delivered = delivered or bool(held[INPUT.name])
    # Instance settings were recorded without a person speaking to a Context.
    assert delivered is (scenario != "instance_settings")


@contextmanager
def _rows(store: Path) -> Iterator[RowReader]:
    with closing(sqlite3.connect(f"file:{store}?immutable=1", uri=True)) as connection:
        yield RowReader(SQLiteRows(connection, LogPosition(0)))


def _work_phases(store: Path) -> dict[str, str]:
    """Each stored WorkItem's goal and phase, as the released build stored it."""

    with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
        rows = connection.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = 'context.work_item'"
        ).fetchall()
    items = [json.loads(unpack_record_payload(payload)) for (payload,) in rows]
    return {str(item["goal"]): str(item["phase"]) for item in items}


async def test_a_work_item_a_released_build_left_created_opens_active(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "retired_subscriptions" / "instance", root)
    stores = tuple(sorted((root / "contexts").glob("*/domain.db")))
    assert {
        goal: phase for store in stores for goal, phase in _work_phases(store).items()
    } == {"Keep the log": "ready"}

    await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *stores)
    )

    items: list[WorkItemRecord] = []
    for store in stores:
        with _rows(store) as rows:
            items.extend(rows.all(WORK_ITEM))
    assert [(item.goal, item.phase) for item in items] == [
        ("Keep the log", WorkPhase.ACTIVE)
    ]


@pytest.mark.parametrize(
    ("scenario", "ended_by_the_upgrade"),
    [("two_steps", False), ("idle_maintenance", True)],
)
async def test_an_ended_inference_says_where_in_the_log_it_ended(
    tmp_path: Path, scenario: str, ended_by_the_upgrade: bool
) -> None:
    """An input that arrived earlier was told to it; a later one was not."""

    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    stores = tuple(sorted((root / "contexts").glob("*/domain.db")))
    released = {store: len(_log(store)) for store in stores}

    await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *stores)
    )

    ended: list[bool] = []
    for store in stores:
        with closing(
            sqlite3.connect(f"file:{store}?immutable=1", uri=True)
        ) as connection:
            position_of = dict(
                connection.execute("SELECT message_id, seq FROM message_log")
            )
        with _rows(store) as rows:
            for admission in rows.all(INFERENCE):
                lifecycle = admission.lifecycle
                assert lifecycle is not None
                terminal = lifecycle.terminal_message_id
                if terminal is None:
                    assert lifecycle.settled_position is None
                    continue
                position = position_of[terminal]
                assert lifecycle.settled_position == position
                ended.append(position > released[store])
    assert ended_by_the_upgrade in ended
