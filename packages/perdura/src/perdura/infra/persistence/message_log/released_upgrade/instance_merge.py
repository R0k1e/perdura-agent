"""Merge the Instance partitions into one partition per object.

Revision 5 kept each kind of Instance record in a partition of its own. Each
kind's records move to their object's partition: the record key gains the
kind as its first part, the payload and its digest stay as they were stored,
and the ordinals follow the kinds in the order the partition declares them,
each kind keeping its own order. The resource partition holds one kind and
keeps its name and keys.
"""

from __future__ import annotations

import sqlite3

from perdura.kernel.actor.instance_state_contracts import (
    INSTANCE_OBJECT_PARTITIONS,
    InstanceObjectPartition,
)
from perdura.kernel.messaging.actor_current_state import kind_band

from ..partition_rewrite import reseal_partition_root

_UPDATE_BATCH = 10_000
_MERGING = "merging:"

# The partition each kind's records were stored in before the upgrade.
RETIRED_INSTANCE_PARTITIONS: dict[tuple[str, str], str] = {
    ("instance.directory", "context"): "instance.context_directory_entry",
    ("instance.directory", "root"): "instance.context_root",
    ("instance.settings", "setup"): "instance.setup",
    ("instance.settings", "settings"): "instance.settings",
    ("instance.settings", "model"): "instance.settings_model",
    ("instance.settings", "secret_binding"): ".".join(
        ("instance", "settings_secret_binding")
    ),
    ("instance.settings", "dashboard_seen"): "instance.dashboard_seen",
    ("instance.plugin", "package"): "instance.plugin_package",
    ("instance.plugin", "binding"): "instance.plugin_binding",
    ("instance.plugin", "configuration"): "instance.plugin_configuration",
    ("instance.plugin", "selection"): "instance.plugin_selection",
    ("instance.plugin", "activation"): "instance.plugin_activation",
    ("instance.connection", "im_discovery"): "instance.im_discovery",
    ("instance.connection", "gateway_profile"): "instance.gateway_profile",
    ("instance.connection", "gateway_session"): "instance.gateway_session",
    ("instance.connection", "gateway_runtime_failure"): (
        "instance.gateway_runtime_failure"
    ),
    ("instance.connection", "gateway_runtime_ready"): "instance.gateway_runtime_ready",
    ("instance.connection", "email_connection"): "instance.email_connection",
    ("instance.connection", "email_binding"): "instance.email_binding",
    ("instance.connection", "webhook_endpoint"): "instance.webhook_endpoint",
    ("instance.connection", "webhook_delivery"): "instance.webhook_delivery",
}

_DECLARED_KINDS = {
    (partition.partition.value, kind.kind)
    for partition in INSTANCE_OBJECT_PARTITIONS
    for kind in partition.kinds
}
if _DECLARED_KINDS != set(RETIRED_INSTANCE_PARTITIONS):
    raise ValueError(
        "instance_merge.py: every Instance kind needs the partition revision 5 "
        f"stored it in; declared={sorted(_DECLARED_KINDS)!r} "
        f"retired={sorted(RETIRED_INSTANCE_PARTITIONS)!r}"
    )

# Revision 5 always holds this partition, and revision 6 never does.
_RETIRED_MARKER = "instance.setup"


def _stage(connection: sqlite3.Connection, target: InstanceObjectPartition) -> None:
    """Move every kind's records under a staging name for its partition."""

    staging = f"{_MERGING}{target.partition.value}"
    connection.execute(
        "INSERT INTO actor_state_partition "
        "(partition, record_count, last_changed_position) VALUES (?, 0, 0)",
        (staging,),
    )
    offset = 0
    changed = 0
    for kind in target.kinds:
        source = RETIRED_INSTANCE_PARTITIONS[(target.partition.value, str(kind.kind))]
        descriptor = connection.execute(
            "SELECT record_count, last_changed_position FROM actor_state_partition "
            "WHERE partition = ?",
            (source,),
        ).fetchone()
        if descriptor is None:
            raise ValueError(
                f"A revision 5 Instance store lacks a partition; partition={source!r}"
            )
        count, last_changed = int(descriptor[0]), int(descriptor[1])
        band = kind_band(target.partition, f"{kind.kind}\0")
        rows = connection.execute(
            "SELECT record_key, ordinal FROM actor_state_record "
            "WHERE partition = ? ORDER BY ordinal",
            (source,),
        ).fetchall()
        if [int(ordinal) for _, ordinal in rows] != list(range(count)):
            raise ValueError(
                "A partition's records do not fill its count before the Instance "
                f"merge; partition={source!r}"
            )
        moved = [
            (staging, f"{kind.kind}\0{key}", band + int(ordinal), source, key)
            for key, ordinal in rows
        ]
        for start in range(0, len(moved), _UPDATE_BATCH):
            connection.executemany(
                "UPDATE actor_state_record SET partition = ?, record_key = ?, "
                "ordinal = ? WHERE partition = ? AND record_key = ?",
                moved[start : start + _UPDATE_BATCH],
            )
        connection.execute(
            "DELETE FROM actor_state_partition WHERE partition = ?", (source,)
        )
        offset += count
        changed = max(changed, last_changed)
    connection.execute(
        "UPDATE actor_state_partition SET record_count = ?, last_changed_position = ? "
        "WHERE partition = ?",
        (offset, changed, staging),
    )


def _publish(connection: sqlite3.Connection, target: InstanceObjectPartition) -> None:
    staging = f"{_MERGING}{target.partition.value}"
    count, changed = connection.execute(
        "SELECT record_count, last_changed_position FROM actor_state_partition "
        "WHERE partition = ?",
        (staging,),
    ).fetchone()
    connection.execute(
        "INSERT INTO actor_state_partition "
        "(partition, record_count, last_changed_position) VALUES (?, ?, ?)",
        (target.partition.value, count, changed),
    )
    connection.execute(
        "UPDATE actor_state_record SET partition = ? WHERE partition = ?",
        (target.partition.value, staging),
    )
    connection.execute(
        "DELETE FROM actor_state_partition WHERE partition = ?", (staging,)
    )


def merge_instance_objects(connection: sqlite3.Connection) -> None:
    """Merge a revision 5 Instance store's partitions into one per object.

    Every source moves aside under a staging name first, so the settings
    object, whose partition keeps a retired partition's name, takes it only
    once that partition is empty. A store already merged passes unchanged.
    """

    root = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "instance":
        return
    if (
        connection.execute(
            "SELECT 1 FROM actor_state_partition WHERE partition = ?",
            (_RETIRED_MARKER,),
        ).fetchone()
        is None
    ):
        return
    for target in INSTANCE_OBJECT_PARTITIONS:
        _stage(connection, target)
    for target in INSTANCE_OBJECT_PARTITIONS:
        _publish(connection, target)
    current = {partition.partition.value for partition in INSTANCE_OBJECT_PARTITIONS}
    current.add("instance.resource")
    left = sorted(
        str(name)
        for (name,) in connection.execute("SELECT partition FROM actor_state_partition")
        if str(name) not in current
    )
    if left:
        raise ValueError(
            f"Partitions no Instance object holds remain after the merge: {left}"
        )
    reseal_partition_root(connection)


__all__ = ["RETIRED_INSTANCE_PARTITIONS", "merge_instance_objects"]
