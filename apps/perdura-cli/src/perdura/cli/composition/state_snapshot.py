"""One exclusive-or-resident exact-current Instance snapshot reader for CLI reads."""

from __future__ import annotations

from os import getpid
from pathlib import Path
from time import time
from uuid import uuid4

import anyio
from perdura.abi.notice.message_definition import MessageScope
from perdura.app.config.host_environment_defaults import (
    discover_host_environment_defaults,
)
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.persistence.instance.store_readiness import (
    hold_validated_instance_store,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.actor_state_recovery import recover_instance_state
from perdura.infra.runtime.instance_lock import (
    InstanceLockHolder,
    InstanceLockUnavailable,
)
from perdura.kernel.actor.instance_current_state import assemble_instance_state
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.instance.definitions import build_instance_message_definitions
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorStateOwnerId,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.message_log import MessageLogError


async def _load_committed_instance_state(instance_root: Path) -> InstanceState:
    """Assemble one committed InstanceState from an exact-current snapshot."""

    definitions, _installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    message_log = await SQLiteMessageLog.open_read_only(
        instance_message_log_path(instance_root),
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
    )
    try:
        recovered = await recover_instance_state(
            message_log,
            host_defaults=discover_host_environment_defaults(),
        )
        return recovered.state
    finally:
        await message_log.close()


async def read_committed_instance_state(instance_root: Path) -> InstanceState:
    holder = InstanceLockHolder(
        pid=getpid(),
        started_at=time(),
        runtime_id=f"cli-state-read-{uuid4().hex}",
    )
    instance_database = instance_message_log_path(instance_root)
    try:
        async with hold_validated_instance_store(
            instance_root=instance_root,
            holder=holder,
        ):
            if not instance_database.is_file():
                return assemble_instance_state(
                    ActorCurrentStateMaterialization(root=None, records=()),
                    host_defaults=discover_host_environment_defaults(),
                )
            return await _load_committed_instance_state(instance_root)
    except InstanceLockUnavailable as lock_error:
        if not instance_database.is_file():
            raise
        try:
            return await _load_committed_instance_state(instance_root)
        except MessageLogError as snapshot_error:
            raise lock_error from snapshot_error


def read_instance_state(instance_root: Path) -> InstanceState:
    """Return the committed instance state, or empty when none exists yet.

    A fresh instance legitimately has no committed instance log, so its absence
    degrades to an empty ``InstanceState`` (and avoids creating the durable log
    as a read side effect). The selected store passes the shared
    exclusive lock-upgrade-gate readiness boundary before loading. If a
    resident process owns the lock, only an exact-current read-only snapshot
    may be loaded; otherwise the resident-holder error remains authoritative.
    When the store is present, its current state is loaded directly; provider
    smoke testing resolves against the resulting owner-scoped
    ``settings.secret_bindings``. Only the missing-store case degrades; any
    failure loading a present store propagates unchanged.
    """

    return anyio.run(read_committed_instance_state, instance_root)
