"""Shared Instance lock, generation-upgrade, and validation boundary."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

from anyio import CancelScope, to_thread
from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreInspection,
    inspect_instance_store_generation,
)
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.instance.store_layout import (
    DOMAIN_DB_NAME,
    create_instance_layout,
    create_instance_root,
    instance_message_log_path,
)
from perdura.infra.persistence.instance.upgrade_backup import (
    back_up_before_conversion,
    refuse_unfinished_restore,
)
from perdura.infra.persistence.message_log.schema import read_store_generation
from perdura.infra.persistence.message_log.store_publication import (
    reclaim_store_reservations,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
    read_instance_lock_holder,
)


async def _release_instance_lock(lock: InstanceLock) -> None:
    with CancelScope(shield=True):
        await to_thread.run_sync(lock.release)


def _earlier_version(
    last: InstanceLockHolder | None, holder: InstanceLockHolder
) -> str | None:
    """The version that last ran on the Instance, unless that was this one."""

    if last is None or last.product_version == holder.product_version:
        return None
    return last.product_version


@asynccontextmanager
async def hold_validated_instance_store(
    *,
    instance_root: Path,
    holder: InstanceLockHolder,
) -> AsyncIterator[InstanceStoreInspection]:
    """Expose one Instance after upgrade and current-generation validation.

    Every caller owns the lock for the complete upgrade and inspection scope.
    Stores of an older format are backed up before the first one is converted.
    """

    lock_path = instance_lock_path(instance_root)
    last_holder = await to_thread.run_sync(read_instance_lock_holder, lock_path)
    lock = InstanceLock(path=lock_path, holder=holder)
    await to_thread.run_sync(lock.acquire)
    try:
        await to_thread.run_sync(refuse_unfinished_restore, instance_root)
        await to_thread.run_sync(create_instance_root, instance_root)
        await to_thread.run_sync(reclaim_store_reservations, instance_root)
        instance_database = instance_message_log_path(instance_root)
        if instance_database.exists():
            await to_thread.run_sync(read_store_generation, instance_database)
        inspection = await inspect_instance_store_generation(instance_root)
        await to_thread.run_sync(create_instance_layout, instance_root)
        databases = (
            *(
                (inspection.instance_log_path,)
                if inspection.instance_log_exists
                else ()
            ),
            *(root / DOMAIN_DB_NAME for root in inspection.context_roots),
        )
        await to_thread.run_sync(
            partial(
                back_up_before_conversion,
                inspection,
                product_version=_earlier_version(last_holder, holder),
            )
        )
        await run_message_log_generation_upgrades(instance_root, databases)
        yield inspection
    finally:
        await _release_instance_lock(lock)


__all__ = ["hold_validated_instance_store"]
