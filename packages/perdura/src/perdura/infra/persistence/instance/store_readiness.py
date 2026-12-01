"""Shared Instance lock, generation-upgrade, and validation boundary."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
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
from perdura.infra.persistence.message_log.schema import read_store_generation
from perdura.infra.persistence.message_log.store_publication import (
    reclaim_store_reservations,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)


async def _release_instance_lock(lock: InstanceLock) -> None:
    with CancelScope(shield=True):
        await to_thread.run_sync(lock.release)


@asynccontextmanager
async def hold_validated_instance_store(
    *,
    instance_root: Path,
    holder: InstanceLockHolder,
) -> AsyncIterator[InstanceStoreInspection]:
    """Expose one Instance after upgrade and current-generation validation.

    Every caller owns the lock for the complete upgrade and inspection scope.
    """

    lock = InstanceLock(path=instance_lock_path(instance_root), holder=holder)
    await to_thread.run_sync(lock.acquire)
    try:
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
        await run_message_log_generation_upgrades(instance_root, databases)
        yield inspection
    finally:
        await _release_instance_lock(lock)


__all__ = ["hold_validated_instance_store"]
