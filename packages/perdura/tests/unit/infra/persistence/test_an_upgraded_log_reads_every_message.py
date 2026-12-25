"""Every Message a release logged is still read after its store is upgraded."""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_definitions import context_message_registry
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.codec import RUN_CONFIGURATION_MESSAGE_NAMES
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
    publish_message_log_upgrade,
)
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_owner,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.messages import RunAdmitted
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.run.messages import RunChanged
from perdura.primitive.identities import LogPosition

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

_WORK = Path(__file__).parents[3] / "fixtures" / "persisted" / "released_step_work_1"
_STORES = sorted(
    str(store.relative_to(_WORK))
    for store in _WORK.glob("*/instance/contexts/*/domain.db")
)


@pytest.mark.parametrize("store", _STORES)
async def test_an_upgraded_context_reads_its_whole_log(
    tmp_path: Path, store: str
) -> None:
    owner = tmp_path / "context"
    shutil.copytree((_WORK / store).parent, owner)
    database = owner / "domain.db"
    with closing(sqlite3.connect(database)) as connection:
        released = released_owner(connection)
        logged = {
            str(name)
            for (name,) in connection.execute("SELECT DISTINCT name FROM message_log")
        }
    assert released is not None
    publish_message_log_upgrade(database, plan=plan_message_log_generation(database))

    log = await SQLiteMessageLog.open(
        database,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(released.owner_id),
        existing_only=True,
    )
    try:
        after = LogPosition(0)
        configured = 0
        while page := await log.read_after(after, limit=100):
            after = page[-1][0]
            configured += sum(
                isinstance(message.data, RunAdmitted | RunChanged)
                and bool(message.data.run.configuration.model_dump())
                for _position, _version, message in page
            )
        assert after == await log.high_water()
        # What a Run was given is in the rows of the Context now.
        assert (configured > 0) == bool(logged & RUN_CONFIGURATION_MESSAGE_NAMES)
    finally:
        await log.close()
