"""Revision 6 keeps one current-state partition per Context object.

Upgrading a released store leaves exactly the declared object partitions, each
holding the records of every kind it declares, and a store an unreleased build
wrote in the earlier shape of revision 6 is refused with what to do instead.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from helpers.revision5_partitions import split_context_objects
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.current_state_record import (
    EARLIER_SHAPE_GUIDANCE,
    read_current_state_partitions,
)
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
    publish_message_log_upgrade,
)
from perdura.kernel.context.partitions.catalog import CONTEXT_PARTITION_CONTRACTS
from perdura.kernel.messaging.actor_state_partitions import CONTEXT_STATE_PARTITIONS

pytestmark = [pytest.mark.no_dashboard_release_input]

_PERSISTED = Path(__file__).parents[3] / "fixtures" / "persisted"
# One released Context store of revision 1 and one of revision 4.
_STORES = {
    1: "message_log_generation_1/instance/contexts/"
    "2ef6a535e8b5145059a8c07894d0d25059f83ea25aa5fe0fdc39b522bcc75268/domain.db",
    4: "native_inference_pre_authority_1/instance/contexts/"
    "7ed3dd4154ab83bfd0c6379967a4986fa3fcd1d28fd4a327f4a7e44cce2179aa/domain.db",
}


def _upgraded(tmp_path: Path, revision: int) -> Path:
    database = tmp_path / "domain.db"
    shutil.copyfile(_PERSISTED / _STORES[revision], database)
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (revision,)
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


@pytest.mark.parametrize("revision", sorted(_STORES))
def test_an_upgraded_store_holds_one_partition_per_object(
    tmp_path: Path, revision: int
) -> None:
    database = _upgraded(tmp_path, revision)

    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (6,)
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


def test_a_store_in_the_earlier_revision_6_shape_is_refused(tmp_path: Path) -> None:
    database = _upgraded(tmp_path, 4)
    with sqlite3.connect(database) as connection:
        split_context_objects(connection)
        assert connection.execute("PRAGMA user_version").fetchone() == (6,)

    with pytest.raises(ValueError, match="partition catalog") as refused:
        read_current_state_partitions(
            database, scope=MessageScope.CONTEXT, partitions=CONTEXT_STATE_PARTITIONS
        )
    assert EARLIER_SHAPE_GUIDANCE in str(refused.value)
