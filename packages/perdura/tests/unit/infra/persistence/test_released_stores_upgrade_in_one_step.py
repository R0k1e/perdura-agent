"""Every store the released v0.1.4 wrote upgrades in one step and decodes whole.

Each case copies one Instance of `released_step_work_1`, which a v0.1.4 Host
left stopped in one Step-era state, upgrades every store of it with the
registered chain, and reads every record of every store back into its state.
"""

from __future__ import annotations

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
from perdura.kernel.actor.instance_current_state import assemble_instance_state
from perdura.kernel.context.current_state import assemble_context_state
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
    assert delivered
