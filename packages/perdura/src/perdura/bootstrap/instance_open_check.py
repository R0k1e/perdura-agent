"""Open every ready Context of a just-started Host once.

A version switch confirms an installed version by starting its Host on the
Instance with this check: readiness already follows the whole-Instance store
inspection and upgrade, and opening every Context owner additionally exercises
each Context's definitions, pins and history validation.
"""

from __future__ import annotations

from typing import Protocol

from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict

INSTANCE_OPEN_CHECK_SCHEMA_VERSION = 1


class ContextOwners(Protocol):
    @property
    def state(self) -> InstanceState: ...

    async def context_snapshot(self, context_id: ContextId) -> ContextState: ...


class ContextOpenRefusal(BaseModel):
    """One ready Context whose owner could not open."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    reason: str


class InstanceOpenReport(BaseModel):
    """Which ready Contexts opened and which refused."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = INSTANCE_OPEN_CHECK_SCHEMA_VERSION
    opened: tuple[ContextId, ...]
    refused: tuple[ContextOpenRefusal, ...]


async def open_every_context(runtime: ContextOwners) -> InstanceOpenReport:
    opened: list[ContextId] = []
    refused: list[ContextOpenRefusal] = []
    for entry in runtime.state.contexts.entries:
        if entry.phase is not ContextProvisioningPhase.READY:
            continue
        context_id = entry.intent.context_id
        try:
            await runtime.context_snapshot(context_id)
        except ContextRuntimeUnavailableError as error:
            cause = error.__cause__ if error.__cause__ is not None else error
            refused.append(
                ContextOpenRefusal(
                    context_id=context_id, reason=f"{type(cause).__name__}: {cause}"
                )
            )
        else:
            opened.append(context_id)
    return InstanceOpenReport(opened=tuple(opened), refused=tuple(refused))


__all__ = [
    "INSTANCE_OPEN_CHECK_SCHEMA_VERSION",
    "ContextOpenRefusal",
    "ContextOwners",
    "InstanceOpenReport",
    "open_every_context",
]
