"""Current File policy source for transient native execution artifacts."""

from pathlib import Path
from typing import Self

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionDecision,
    PermissionRequirement,
)
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId
from pydantic import BaseModel, ConfigDict, Field, model_validator


class CurrentFilePolicy(BaseModel):
    """A full current lineage proof, never another permission evaluator."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_id: InstanceId
    context_id: ContextId
    goal_epoch: int = Field(ge=0)
    lineage: ContextLineage
    agent_root: Path | None = None
    workspace_root: Path | None = None
    personal_root: Path | None = None
    home: Path | None = None
    # Temporary grants of the one subscription this policy observes for: the
    # goal's task grants and the Allow once its registration took.
    granted: tuple[AlwaysAllowEntry, ...] = ()
    # The scheduled command this policy launches for. Its process may write
    # the paths outside the writable roots a grant covers for it.
    subscription_id: str | None = None

    @model_validator(mode="after")
    def _require_actual_leaf(self) -> Self:
        leaf = self.lineage.nodes[-1]
        if (
            leaf.context_id != self.context_id
            or leaf.permission_goal_epoch != self.goal_epoch
        ):
            raise ValueError(
                "File policy must describe its actual Context and goal epoch"
            )
        return self

    def same_execution_authority(self, other: Self) -> bool:
        """Compare sandbox admission without presentation or control metadata."""
        return (
            self.model_dump(exclude={"lineage"})
            == other.model_dump(exclude={"lineage"})
            and self.lineage.model_dump(exclude={"nodes"})
            == other.lineage.model_dump(exclude={"nodes"})
            and len(self.lineage.nodes) == len(other.lineage.nodes)
            and all(
                left.context_id == right.context_id
                and left.parent_context_id == right.parent_context_id
                and left.layer == right.layer
                and left.lifecycle == right.lifecycle
                and left.permission_goal_epoch == right.permission_goal_epoch
                and left.declarations == right.declarations
                for left, right in zip(
                    self.lineage.nodes, other.lineage.nodes, strict=True
                )
            )
        )

    def resolve(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: tuple[
            tuple[PermissionRequirement, tuple[FilesystemPermissionObject, ...]], ...
        ] = (),
    ) -> ObjectPermissionDecision:
        if any(item.object.instance_id != self.instance_id for item in requirements):
            raise ValueError("File execution requirements belong to another Instance")
        return resolve_context_permissions(
            self.lineage,
            requirements,
            goal_epoch=self.goal_epoch,
            ownership=ownership,
            refusal_aliases=refusal_aliases,
            agent_root=self.agent_root,
            workspace_root=self.workspace_root,
            personal_root=self.personal_root,
            home=self.home,
            granted=self.granted,
        )
