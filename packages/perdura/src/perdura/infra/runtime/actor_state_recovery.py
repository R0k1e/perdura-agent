"""Read the rows an Instance store has committed."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from time import perf_counter

from loguru import logger
from perdura.abi.notice.message_definition import MessageScope
from perdura.app.config.host_environment_defaults import (
    discover_host_environment_defaults,
)
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.instance.definitions import build_instance_message_definitions
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.message_log import (
    ActorCurrentStateInvalid,
    StoredRowInvalid,
)


async def read_instance_rows(message_log: SQLiteMessageLog) -> InstanceRows:
    """Every row of one committed position.

    The Host supplies the zone an Instance runs in while none was set. It is
    the only thing the Host is the authority for, and it is never stored, so
    an Instance that set none follows the Host it is moved to.
    """

    started_at = perf_counter()
    host_timezone = discover_host_environment_defaults().timezone_name
    try:
        rows = await message_log.read_rows(
            partial(InstanceRows.read, host_timezone=host_timezone)
        )
    except (ValueError, StoredRowInvalid) as error:
        raise ActorCurrentStateInvalid(
            path=message_log.path,
            scope=message_log.scope,
            reason=f"{type(error).__name__}: {error}",
        ) from error
    logger.debug(
        "[instance-rows] read path={} position={} duration_ms={:.3f}",
        message_log.path,
        rows.log_position,
        (perf_counter() - started_at) * 1000,
    )
    return rows


async def read_committed_context_directory(instance_root: Path) -> ContextDirectory:
    """Read parent links from the committed Instance current state.

    The caller distinguishes a missing canonical log from an unreadable one.
    This opens that log read-only and does not create it, list context
    directories, or infer containment from their paths.
    """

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
        return (await read_instance_rows(message_log)).contexts
    finally:
        await message_log.close()


__all__ = ["read_committed_context_directory", "read_instance_rows"]
