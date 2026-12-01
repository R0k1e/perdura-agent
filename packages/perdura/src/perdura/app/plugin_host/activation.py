"""Plugin activation truth DTO (contract-pure).

The single owner-scoped activation record and its constructor. The host-side
activation runtime context, callback Protocol, and migration predicate live in
``perdura.app.plugin_host.activation`` (they reference kernel/framework ports)
and import this DTO downward.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.ownership import INSTANCE_OWNER_ID, OwnerScopeKind


@runtime_checkable
class PluginActivationCallback(Protocol):
    def __call__(self, ctx: PluginActivationRuntimeContext) -> object: ...


@dataclass(frozen=True)
class PluginActivationRuntimeContext:
    owner_kind: OwnerScopeKind
    owner_id: str
    name: str
    plugin_version: str
    context_origin: ContextRevision | None = None

    def __post_init__(self) -> None:
        if self.owner_kind is OwnerScopeKind.INSTANCE:
            if self.owner_id != INSTANCE_OWNER_ID or self.context_origin is not None:
                raise ValueError(
                    "Instance Plugin activation requires its exact administration owner"
                )
        elif self.owner_kind is OwnerScopeKind.CONTEXT:
            if (
                self.context_origin is None
                or self.context_origin.context_id != self.owner_id
            ):
                raise ValueError(
                    "Context Plugin activation requires its exact admitted origin"
                )
        else:
            raise ValueError("Plugin activation requires Instance or Context ownership")


__all__ = [
    "PluginActivationCallback",
    "PluginActivationRuntimeContext",
]
