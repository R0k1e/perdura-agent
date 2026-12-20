"""Bind live filesystem ownership and the sole permission resolver to one origin."""

from dataclasses import dataclass

from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    ObjectPermissionDecision,
    PermissionRequirement,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    ContextSnapshotPort,
)
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.runtime_projection import (
    explicit_run_security,
)
from perdura.primitive.identities import ContextId


@dataclass(frozen=True)
class HeldPermissionLineage:
    contexts: ContextSnapshotPort
    configurations: ContextRuntimeQueries
    coordinator: ContextAdmissionCoordinator

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        self.coordinator.require_held()
        state = await self.contexts.snapshot(context_id)
        return await self.configurations.lineage_for_held(state)

    def resolve_lineage(self, lineage: ContextLineage) -> ResolvedContext:
        return self.configurations.resolve_lineage(lineage)


@dataclass(frozen=True)
class RunLivePermissions:
    run: RunRecord
    live_permissions: ContextLivePermissions
    filesystems: CurrentRunFilesystem
    coordinator: ContextAdmissionCoordinator

    async def resolve(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> ObjectPermissionDecision:
        if self.coordinator.held_by_current_task():
            return await self._resolve_held(
                requirements, ownership=ownership, refusal_aliases=refusal_aliases
            )
        async with self.coordinator.hold():
            return await self._resolve_held(
                requirements, ownership=ownership, refusal_aliases=refusal_aliases
            )

    async def _resolve_held(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...],
        refusal_aliases: FilesystemRefusalAliases,
    ) -> ObjectPermissionDecision:
        self.coordinator.require_held()
        projection = await self.filesystems.projection_held(self.run)
        return await self.live_permissions.resolve(
            requirements,
            ownership=ownership,
            refusal_aliases=refusal_aliases,
            agent_root=projection.shared_root,
            workspace_root=projection.workdir,
            personal_root=projection.user_root,
            flags=explicit_run_security(self.run.configuration),
        )


@dataclass(frozen=True)
class CodeRunLivePermissions:
    """The Context's current permissions, for a call its running code makes.

    Code freezes no configuration: the roots come from the Context as it is
    now, under the flags of the request that submitted the code.
    """

    context_id: ContextId
    security: RequestFlags
    contexts: ContextSnapshotPort
    configurations: ContextRuntimeQueries
    live_permissions: ContextLivePermissions
    filesystems: CurrentRunFilesystem
    coordinator: ContextAdmissionCoordinator

    async def resolve(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> ObjectPermissionDecision:
        if not self.coordinator.held_by_current_task():
            async with self.coordinator.hold():
                return await self.resolve(
                    requirements, ownership=ownership, refusal_aliases=refusal_aliases
                )
        state = await self.contexts.snapshot(self.context_id)
        projection = self.filesystems.context_projection_held(
            await self.configurations.configuration_for_held(state)
        )
        return await self.live_permissions.resolve(
            requirements,
            ownership=ownership,
            refusal_aliases=refusal_aliases,
            agent_root=projection.shared_root,
            workspace_root=projection.workdir,
            personal_root=projection.user_root,
            flags=self.security,
        )


@dataclass(frozen=True)
class RunLivePermissionFactory:
    contexts: ContextSnapshotPort
    configurations: ContextRuntimeQueries
    coordinator: ContextAdmissionCoordinator
    filesystems: CurrentRunFilesystem

    def __call__(
        self, activation: RunActivation, profile: SandboxProfile
    ) -> RunLivePermissions:
        return self.for_run(activation)

    def for_context(self, context_id: ContextId) -> "ContextOwnedPermissions":
        source = HeldPermissionLineage(
            self.contexts, self.configurations, self.coordinator
        )
        return ContextOwnedPermissions(
            ContextLivePermissions(context_id, source), self.coordinator
        )

    def for_code_run(
        self, context_id: ContextId, security: RequestFlags
    ) -> CodeRunLivePermissions:
        source = HeldPermissionLineage(
            self.contexts, self.configurations, self.coordinator
        )
        return CodeRunLivePermissions(
            context_id,
            security,
            self.contexts,
            self.configurations,
            ContextLivePermissions(context_id, source),
            self.filesystems,
            self.coordinator,
        )

    def for_run(self, activation: RunActivation) -> RunLivePermissions:
        source = HeldPermissionLineage(
            self.contexts, self.configurations, self.coordinator
        )
        live_permissions = ContextLivePermissions(
            activation.run.invocation.context_id, source
        )
        return RunLivePermissions(
            activation.run,
            live_permissions,
            self.filesystems,
            self.coordinator,
        )


@dataclass(frozen=True)
class ContextOwnedPermissions:
    """The Context's current permissions, for a resource's own background activity.

    It reads the live lineage and nothing of any Run: no Run phase, attempt or
    goal epoch gates it, and it holds no filesystem view, so only the object
    requirements a caller names are resolved.
    """

    live_permissions: ContextLivePermissions
    coordinator: ContextAdmissionCoordinator

    async def resolve(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> ObjectPermissionDecision:
        if self.coordinator.held_by_current_task():
            return await self.live_permissions.resolve(
                requirements, ownership=ownership
            )
        async with self.coordinator.hold():
            return await self.live_permissions.resolve(
                requirements, ownership=ownership
            )
