"""Resolve the current and admitted Context directory capabilities."""

from pathlib import Path
from typing import Protocol

from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
)
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_shared_root,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.workspace import workspace_of
from perdura.kernel.execution.sandbox_errors import WorkspaceFolderMissing
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import ContextId


class ContextDeclarationsPort(Protocol):
    async def now(self, context_id: ContextId) -> ContextNow: ...


class CurrentRunFilesystem:
    def __init__(
        self,
        *,
        contexts: ContextDeclarationsPort,
        configurations: ContextRuntimeQueries,
        coordinator: ContextAdmissionCoordinator,
        directories: ContextDirectories,
    ) -> None:
        self._contexts = contexts
        self._configurations = configurations
        self._coordinator = coordinator
        self._directories = directories

    def _projection(
        self,
        context_id: ContextId,
        personal: ContextId,
        workspace_id: ContextId | None,
    ) -> ContextFilesystemProjection:
        owner = workspace_id or personal
        workspace = self._directories.roots(owner)
        user = self._directories.roots(personal)
        return ContextFilesystemProjection(
            context_id=context_id,
            run_id=None,
            workdir=workspace.workspace.resolve(),
            shared_root=context_shared_root(
                self._directories.instance_root, context_id
            ).resolve(),
            user_root=user.workspace.resolve(),
            workspace_namespace=workspace.workspace_namespace,
            workspace_owner_context_id=workspace.workspace_owner_context_id,
            user_namespace=user.workspace_namespace,
            user_owner_context_id=user.workspace_owner_context_id,
        )

    def context_projection_held(
        self, configuration: ResolvedContext
    ) -> ContextFilesystemProjection:
        self._coordinator.require_held()
        return self._projection(
            configuration.lineage[-1].context_id,
            configuration.lineage[0].context_id,
            configuration.workspace_id,
        )

    async def authorized_context_projection_held(
        self, configuration: ResolvedContext
    ) -> ContextFilesystemProjection:
        self._coordinator.require_held()
        context_id = configuration.lineage[-1].context_id
        state = await self._contexts.now(context_id)
        await self._configurations.require_context_access_held(context_id)
        lineage = await self._configurations.lineage_for_held(state)
        current = self._projection(
            context_id,
            lineage.nodes[0].context_id,
            workspace_of((node.context_id, node.layer) for node in lineage.nodes),
        )
        admitted = self.context_projection_held(configuration)
        if current != admitted:
            raise PermissionError("Context directory ownership changed")
        return admitted

    def provision_context_directories_held(
        self, projection: ContextFilesystemProjection, owner: ContextId | None
    ) -> None:
        self._coordinator.require_held()
        if owner is not None and self._directories.workspace_folder(owner) is not None:
            # An existing folder is the person's: it is never created here.
            if not projection.workdir.is_dir():
                raise WorkspaceFolderMissing(
                    f"The workspace folder is missing: {projection.workdir}"
                )
            owned: tuple[Path, ...] = (projection.shared_root, projection.user_root)
        else:
            owned = (projection.workdir, projection.shared_root, projection.user_root)
        for directory in owned:
            make_directories(directory)
