"""Current-state-only recovery boundary for scoped Actors."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from loguru import logger
from perdura.abi.notice.message_definition import MessageScope
from perdura.app.config.host_environment_defaults import (
    discover_host_environment_defaults,
)
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.instance_current_state import assemble_instance_state
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.instance.definitions import build_instance_message_definitions
from perdura.kernel.instance.settings_models import HostEnvironmentDefaults
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.actor_state_contracts import ActorStateUpgradeFailed
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.message_log import ActorCurrentStateInvalid
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel, ValidationError


@dataclass(frozen=True)
class ActorStateRecovery[StateT: BaseModel]:
    """One state assembled from the exact materialized high-water."""

    state: StateT
    high_water: LogPosition


async def recover_instance_state(
    message_log: SQLiteMessageLog,
    *,
    host_defaults: HostEnvironmentDefaults,
) -> ActorStateRecovery[InstanceState]:
    started_at = perf_counter()
    materialization = await message_log.read_current_state()
    try:
        state = assemble_instance_state(
            materialization,
            host_defaults=host_defaults,
        )
    except (ActorStateUpgradeFailed, ValidationError, ValueError) as error:
        raise ActorCurrentStateInvalid(
            path=message_log.path,
            scope=message_log.scope,
            reason=f"{type(error).__name__}: {error}",
        ) from error
    _log_recovery(
        message_log=message_log,
        position=state.log_position,
        started_at=started_at,
    )
    return ActorStateRecovery(
        state=state,
        high_water=state.log_position,
    )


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
        recovered = await recover_instance_state(
            message_log,
            host_defaults=discover_host_environment_defaults(),
        )
    finally:
        await message_log.close()
    return recovered.state.contexts


def _log_recovery(
    *,
    message_log: SQLiteMessageLog,
    position: LogPosition,
    started_at: float,
) -> None:
    duration_ms = (perf_counter() - started_at) * 1000
    logger.debug(
        "[actor-state-recovery] assembled path={} scope={} high_water={} "
        "history_rows_read=0 duration_ms={:.3f}",
        message_log.path,
        message_log.scope.value,
        position,
        duration_ms,
    )


__all__ = [
    "ActorStateRecovery",
    "read_committed_context_directory",
    "recover_instance_state",
]
