"""Live execution authority over the canonical Context lineage reader."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.sandbox_policy import NO_REQUEST_FLAGS, RequestFlags
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    ObjectPermissionDecision,
    PermissionRequirement,
)
from perdura.kernel.context.permissions import (
    grant_scope_options,
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId


class ContextPermissionLineage(Protocol):
    async def lineage(self, context_id: ContextId) -> ContextLineage: ...


@dataclass(frozen=True)
class ContextLivePermissions:
    context_id: ContextId
    source: ContextPermissionLineage

    async def resolve(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
        agent_root: Path | None = None,
        workspace_root: Path | None = None,
        personal_root: Path | None = None,
        home: Path | None = None,
        flags: RequestFlags = NO_REQUEST_FLAGS,
    ) -> ObjectPermissionDecision:
        lineage = await self.source.lineage(self.context_id)
        if lineage.nodes[-1].context_id != self.context_id:
            raise ValueError("Permission lineage belongs to another Context")
        if any(node.lifecycle is not ContextLifecycle.OPEN for node in lineage.nodes):
            raise PermissionError("Context lineage is closed to execution")
        if flags.stated:
            lineage = lineage.model_copy(update=flags.model_dump())
        decision = resolve_context_permissions(
            lineage,
            requirements,
            goal_epoch=lineage.nodes[-1].permission_goal_epoch,
            ownership=ownership,
            refusal_aliases=refusal_aliases,
            agent_root=agent_root,
            workspace_root=workspace_root,
            personal_root=personal_root,
            home=home,
        )
        if not decision.asks:
            return decision
        options = grant_scope_options(lineage, decision.asks, home=home or Path.home())
        return (
            decision.model_copy(update={"scope_options": options})
            if options
            else decision
        )
