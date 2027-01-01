"""Current File policy source for transient native execution artifacts."""

from collections.abc import Iterable
from pathlib import Path, PurePath
from typing import Self

from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    EscalationKind,
    path_is_protected,
    protected_path_roots,
)
from perdura.abi.json import JsonValue
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionDecision,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId, InstanceId
from pydantic import BaseModel, ConfigDict, Field, model_validator


def reported_shell_write(details: JsonValue) -> PermissionRequirement | None:
    """The exact write a shell report can submit to the live permission policy."""
    path = details.get("denied_path") if isinstance(details, dict) else None
    if (
        not isinstance(path, str)
        or not Path(path).is_absolute()
        or path_is_protected(Path(path), home=Path.home(), instance_private_root=None)
    ):
        return None
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=path,
            extent=FilesystemObjectExtent.EXACT,
        ),
        level=PermissionLevel.READ_WRITE,
    )


def names_leading_to(directory: PurePath, paths: Iterable[PurePath]) -> frozenset[str]:
    """The entries of a directory that are, or hold, one of these paths."""

    depth = len(directory.parts)
    return frozenset(
        path.parts[depth]
        for path in paths
        if len(path.parts) > depth and path.parts[:depth] == directory.parts
    )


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
    # What the one subscription this policy observes for adds to the grants of
    # its lineage: the Allow once its registration took.
    granted: tuple[AlwaysAllowEntry, ...] = ()
    # The subscription this policy launches for. Its process may write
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

    def keeps_authority_of(
        self, earlier: Self, taken_back: frozenset[AlwaysAllowEntry] = frozenset()
    ) -> bool:
        """Whether a process started under ``earlier`` holds nothing this refuses.

        Running code and its process stay when this holds. Every call to the
        Host is checked under the policy of that moment, so a change of
        Plugins, secrets, accounts, settings or the approval policy ends no
        code. What the process holds in itself no later check takes back: its
        sandbox mode and file roots, its network, and the files and endpoints
        it may already have open. Each of those must be allowed as before.

        ``taken_back`` is what a person took back since ``earlier`` was read. A
        process may have opened something under it although neither policy
        states it, or although it was given again.
        """

        before, after = earlier.lineage, self.lineage
        return (
            self.model_dump(exclude={"lineage", "granted"})
            == earlier.model_dump(exclude={"lineage", "granted"})
            and before.instance_private_root == after.instance_private_root
            and set(after.protected_read_roots) <= set(before.protected_read_roots)
            and SANDBOX_ORDER.index(before.sandbox)
            <= SANDBOX_ORDER.index(after.sandbox)
            and before.network <= after.network
            and _held_entries(earlier) <= _held_entries(self)
            and {entry for entry in taken_back if entry.kind in _HELD_KINDS}
            <= set(after.always_allow)
            and [_node_identity(node) for node in before.nodes]
            == [_node_identity(node) for node in after.nodes]
        )

    def protects_nothing_in(self, directory: PurePath) -> bool:
        """Whether no protected path is, holds or lies in this directory."""

        return self.protected_names_in(directory) == frozenset()

    def protected_names_in(self, directory: PurePath) -> frozenset[str] | None:
        """The entries of a directory that are, or lead to, a protected path.

        `None` when the directory is itself inside a protected path, so every
        entry is. Any other entry is read as its directory is.
        """

        private = self.lineage.instance_private_root
        roots = (
            *protected_path_roots(
                self.home or Path.home(), None if private is None else PurePath(private)
            ),
            *(PurePath(root) for root in self.lineage.protected_read_roots),
        )
        if any(directory.is_relative_to(root) for root in roots):
            return None
        return names_leading_to(directory, roots)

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


# Each mode permits everything the one before it permits.
SANDBOX_ORDER = (
    SandboxMode.READ_ONLY,
    SandboxMode.WORKSPACE_WRITE,
    SandboxMode.FULL_ACCESS,
)


# What a grant of these lets a process open, it holds until it closes it. The
# Host performs the other kinds itself and checks each call.
_HELD_KINDS = frozenset(
    {
        EscalationKind.WRITE_OUTSIDE,
        EscalationKind.READ_PROTECTED,
        EscalationKind.NETWORK,
    }
)


def _held_entries(policy: CurrentFilePolicy) -> frozenset[AlwaysAllowEntry]:
    return frozenset(
        entry
        for entry in (
            *policy.lineage.always_allow,
            *policy.lineage.workspace_grants,
            *policy.granted,
        )
        if entry.kind in _HELD_KINDS
    )


def _node_identity(node: ContextRecord) -> tuple[object, ...]:
    return (
        node.context_id,
        node.parent_context_id,
        node.layer,
        node.lifecycle,
        node.permission_goal_epoch,
    )
