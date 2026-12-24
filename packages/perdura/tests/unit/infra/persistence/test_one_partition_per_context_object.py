"""The current revision keeps one current-state partition per Context object.

Upgrading a released store leaves exactly the declared object partitions, each
holding the records of every kind it declares.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_partitions,
)
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
    publish_message_log_upgrade,
)
from perdura.infra.persistence.message_log.generation_upgrade import (
    CURRENT_MESSAGE_LOG_GENERATION,
)
from perdura.kernel.context.partitions.catalog import CONTEXT_PARTITION_CONTRACTS
from perdura.kernel.messaging.actor_state_partitions import CONTEXT_STATE_PARTITIONS

pytestmark = [pytest.mark.no_dashboard_release_input]

_PERSISTED = Path(__file__).parents[3] / "fixtures" / "persisted"
# Released Context stores: one that ran natively and one that ran in Steps.
_STORES = {
    "native": "message_log_generation_1/instance/contexts/"
    "2ef6a535e8b5145059a8c07894d0d25059f83ea25aa5fe0fdc39b522bcc75268/domain.db",
    "steps": "released_step_work_1/awaiting_approval/instance/contexts/"
    "79f9706963b995b38d993a7ed02614652f49134e3db4a0ab4cccc5f6b91f75f7/domain.db",
}


def _upgraded(tmp_path: Path, store: str) -> Path:
    # The whole Context directory: its result bodies sit beside the store.
    source = _PERSISTED / _STORES[store]
    shutil.copytree(source.parent, tmp_path / "context")
    database = tmp_path / "context" / source.name
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
    publish_message_log_upgrade(database, plan=plan_message_log_generation(database))
    return database


def _record_counts(database: Path) -> dict[str, int]:
    with sqlite3.connect(database) as connection:
        return {
            str(partition): int(count)
            for partition, count in connection.execute(
                "SELECT partition, COUNT(*) FROM actor_state_record GROUP BY partition"
            )
        }


@pytest.mark.parametrize("store", sorted(_STORES))
def test_an_upgraded_store_holds_one_partition_per_object(
    tmp_path: Path, store: str
) -> None:
    database = _upgraded(tmp_path, store)

    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (
            CURRENT_MESSAGE_LOG_GENERATION,
        )
        stored = [
            str(name)
            for (name,) in connection.execute(
                "SELECT partition FROM actor_state_partition ORDER BY partition"
            )
        ]
    assert len(CONTEXT_STATE_PARTITIONS) == 18
    assert stored == sorted(partition.value for partition in CONTEXT_STATE_PARTITIONS)
    assert set(_record_counts(database)) <= set(stored)
    materialization = read_current_state_partitions(
        database, scope=MessageScope.CONTEXT, partitions=CONTEXT_STATE_PARTITIONS
    )
    for declaration in CONTEXT_PARTITION_CONTRACTS:
        for record in materialization.records_for_partition(declaration.partition):
            declaration.decode_record(record)
    # Inputs live as Inbox entries alone: no frame, Run delivery or result
    # store kind is left.
    with sqlite3.connect(database) as connection:
        kinds = {
            (str(partition), bytes(key).split(b"\0", 1)[0].decode())
            for partition, key in connection.execute(
                "SELECT partition, CAST(record_key AS BLOB) FROM actor_state_record"
                " WHERE partition IN ('context.inbox', 'context.work',"
                " 'context.legacy_execution')"
            )
        }
    assert {kind for partition, kind in kinds if partition == "context.inbox"} <= {
        "entry",
        "settled",
    }
    assert not {kind for _, kind in kinds} & {
        "frame",
        "delivery",
        "run_inbox_frame",
        "run_inbox_delivery",
        "conversation_input",
        "result_store",
    }
