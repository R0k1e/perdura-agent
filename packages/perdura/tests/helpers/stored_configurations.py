"""Damage what a Context's store holds of one ended Run's configuration."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.record_payload import (
    unpack_record_payload,
)
from perdura.kernel.context.partitions.configuration import CONTEXT_RUN_CONFIGURATION
from perdura.kernel.context.partitions.legacy_execution import CONTEXT_RUN
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.kernel.run.models import RunRecord
from perdura.primitive.json import canonical_json

from helpers.http_sdk_lane_app import LaneHost, headers


async def admit_later_runs_under_another_configuration(host: LaneHost) -> None:
    """Keep a later Run from recording, or needing, the configuration to damage.

    A Host that stops may already have admitted the Run that answers the end of
    its code, and Runs with equal settings share one stored configuration.
    """

    changed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"profile": {"user_timezone": "Asia/Tokyo"}},
        headers=headers("another-configuration", "another-configuration"),
    )
    assert changed.status_code == 200, changed.text


def forget_request_flags(instance_root: Path, run: RunRecord) -> None:
    """Store one Run as before Runs recorded their flags. No Host may be running."""

    key = str(CONTEXT_RUN.key(str(run.invocation.run_id)))
    store = context_store_path(instance_root, run.invocation.context_id)
    with closing(sqlite3.connect(store)) as connection, connection:
        (stored,) = connection.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = ? AND record_key = ?",
            (CONTEXT_RUN.partition.value, key),
        ).fetchone()
        record = json.loads(unpack_record_payload(stored))
        del record["request_flags"]
        payload = canonical_json(record)
        connection.execute(
            "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
            "WHERE partition = ? AND record_key = ?",
            (
                payload,
                sha256(payload.encode()).hexdigest(),
                CONTEXT_RUN.partition.value,
                key,
            ),
        )


def damage_run_configuration(instance_root: Path, run: RunRecord) -> None:
    """Leave a configuration that does not read. No Host may be running."""

    digest = configuration_ref(run.configuration).sha256
    store = context_store_path(instance_root, run.invocation.context_id)
    with closing(sqlite3.connect(store)) as connection, connection:
        damaged = connection.execute(
            "UPDATE actor_state_record SET payload_json = '{}' "
            "WHERE partition = ? AND record_key = ?",
            (
                CONTEXT_RUN_CONFIGURATION.partition.value,
                str(CONTEXT_RUN_CONFIGURATION.key(digest)),
            ),
        )
        assert damaged.rowcount == 1


__all__ = [
    "admit_later_runs_under_another_configuration",
    "damage_run_configuration",
    "forget_request_flags",
]
