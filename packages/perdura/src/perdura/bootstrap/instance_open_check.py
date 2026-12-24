"""Open every ready Context of a just-started Host once.

A version switch confirms an installed version by starting its Host on the
Instance with this check: readiness already follows the whole-Instance store
inspection and upgrade, and opening every Context owner additionally exercises
each Context's definitions, pins and history validation.

One damaged Context must not keep an Instance on its version for ever. The check
therefore passes a Context that was already unreadable before the switch, and
names it with its cause.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Protocol

from anyio import to_thread
from loguru import logger
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.instance.damage_before_switch import (
    unreadable_before_switch,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.rows import InstanceRows
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict

INSTANCE_OPEN_CHECK_SCHEMA_VERSION = 2


class ContextOwners(Protocol):
    @property
    def state(self) -> InstanceRows: ...

    async def context_snapshot(self, context_id: ContextId) -> ContextNow:
        """Open the Context and read who it is."""
        ...


class ContextOpenRefusal(BaseModel):
    """One ready Context whose owner could not open."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    reason: str


class InstanceOpenReport(BaseModel):
    """Which ready Contexts opened, and which refused through the switch or before."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = INSTANCE_OPEN_CHECK_SCHEMA_VERSION
    opened: tuple[ContextId, ...]
    refused: tuple[ContextOpenRefusal, ...]
    already_unreadable: tuple[ContextOpenRefusal, ...]


async def open_every_context(
    runtime: ContextOwners, instance_root: Path
) -> InstanceOpenReport:
    opened: list[ContextId] = []
    refused: list[ContextOpenRefusal] = []
    already_unreadable: list[ContextOpenRefusal] = []
    for entry in runtime.state.contexts.entries:
        if entry.phase is not ContextProvisioningPhase.READY:
            continue
        context_id = entry.intent.context_id
        try:
            await runtime.context_snapshot(context_id)
        except ContextRuntimeUnavailableError as error:
            cause = error.__cause__ if error.__cause__ is not None else error
            refusal = ContextOpenRefusal(
                context_id=context_id, reason=f"{type(cause).__name__}: {cause}"
            )
            if await to_thread.run_sync(
                partial(unreadable_before_switch, instance_root, context_id, cause)
            ):
                logger.warning(
                    "Context {} was already unreadable before this version "
                    "switch and stays unavailable: {}",
                    context_id,
                    refusal.reason,
                )
                already_unreadable.append(refusal)
            else:
                refused.append(refusal)
        else:
            opened.append(context_id)
    return InstanceOpenReport(
        opened=tuple(opened),
        refused=tuple(refused),
        already_unreadable=tuple(already_unreadable),
    )


__all__ = [
    "INSTANCE_OPEN_CHECK_SCHEMA_VERSION",
    "ContextOpenRefusal",
    "ContextOwners",
    "InstanceOpenReport",
    "open_every_context",
]
