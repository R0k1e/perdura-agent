"""Every store the released v0.1.4 wrote upgrades in one step and decodes whole.

Each case copies one Instance of `released_step_work_1`, which a v0.1.4 Host
left stopped in one Step-era state, upgrades every store of it with the
registered chain, and reads every record of every store back into its state.
Every log row of each store stays at its position, and the file holds no free
pages.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from helpers.host_environment import TEST_HOST_DEFAULTS
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_partitions,
)
from perdura.infra.persistence.message_log.generation_upgrade import (
    CURRENT_MESSAGE_LOG_GENERATION,
)
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.kernel.actor.instance_current_state import assemble_instance_state
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.messaging.actor_state_partitions import (
    CONTEXT_STATE_PARTITIONS,
    INSTANCE_STATE_PARTITIONS,
)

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

    assert sorted(
        (item.from_generation, item.to_generation) for item in report.upgrades
    ) == [(1, CURRENT_MESSAGE_LOG_GENERATION)] * len(stores)
    instance = assemble_instance_state(
        read_current_state_partitions(
            instance_store,
            scope=MessageScope.INSTANCE,
            partitions=INSTANCE_STATE_PARTITIONS,
        ),
        host_defaults=TEST_HOST_DEFAULTS,
    )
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
        state = assemble_context_state(
            read_current_state_partitions(
                store,
                scope=MessageScope.CONTEXT,
                partitions=CONTEXT_STATE_PARTITIONS,
            )
        )
        delivered = delivered or bool(state.inbox.entries or state.inbox.settled)
    # Instance settings were recorded without a person speaking to a Context.
    assert delivered is (scenario != "instance_settings")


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

    items = [
        item
        for store in stores
        for item in assemble_context_state(
            read_current_state_partitions(
                store, scope=MessageScope.CONTEXT, partitions=CONTEXT_STATE_PARTITIONS
            )
        ).work.items
    ]
    assert [(item.goal, item.phase) for item in items] == [
        ("Keep the log", WorkPhase.ACTIVE)
    ]
