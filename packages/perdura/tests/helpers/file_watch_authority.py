"""Real held Host watch sources and canonical policy for lifecycle fixtures."""

from pathlib import Path
from typing import Protocol

from perdura.abi.plugin.events import FilesystemWatchSource
from perdura.abi.plugin.permission import FilesystemObjectExtent
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.infra.plugin.context_package_materialization import (
    ContextPluginRuntimeView,
)
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.file_watch_authority import FileWatchAuthority
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    HostFilesystemResources,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
    ContextFilesystemRoots,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.models import RunRecord
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import ContextId, RunId

from helpers.instance_rows import instance_rows
from helpers.watch_storage_profile import watch_storage_profile


class WatchRuntime(Protocol):
    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState: ...
    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ContextFilesystemRoots: ...


def prepared_host_watch_source(directory: Path) -> FilesystemWatchSource:
    """Retain metadata from an actual directory; this grants no permission."""
    resources = HostFilesystemResources(None, instance_id=LOCAL_INSTANCE_ID)
    try:
        target = resources.prepare_host_target(
            str(directory.absolute()), extent=FilesystemObjectExtent.DIRECTORY
        )
        try:
            observation = target.observe_route()
            return FilesystemWatchSource(
                identity=target.identity,
                requested_identity=observation.requested_identity,
                aliases=observation.alias_identities,
            )
        finally:
            target.close()
    finally:
        resources.close()


class _CurrentPolicy(ContextRuntimeQueries):
    def __init__(self, coordinator: ContextAdmissionCoordinator):
        self.coordinator = coordinator
        self.prepared: ResolvedContext | None = None
        dispatcher = VFSDispatcher()
        self.view = ContextPluginRuntimeView(
            PluginRegistry(),
            RuntimeDriverRegistry(dispatcher, browser_driver=None),
            dispatcher,
            (),
        )

    async def run_with_configuration(self, run: RunRecord) -> RunRecord:
        return run

    async def runtime_file_policy(self, state: ContextState) -> CurrentFilePolicy:
        self.coordinator.require_held()
        return CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(state.record,)),
        )

    async def configuration_for_held(
        self, state: ContextState, run_id: RunId | None = None
    ) -> ResolvedContext:
        return await self.read_configuration_held(state, run_id)

    async def read_configuration_held(
        self, state: ContextState, run_id: RunId | None = None
    ) -> ResolvedContext:
        self.coordinator.require_held()
        return (
            state.runs[-1] if run_id is None else run_by_id(state, run_id)
        ).configuration

    async def prepare_configuration(self, configuration: ResolvedContext) -> None:
        # The fixture's storage compiler derives its profile without Plugins.
        if self.coordinator.held_by_current_task():
            raise AssertionError("Watch observation preparation holds admission")
        self.prepared = configuration

    def materialized_runtime(
        self, configuration: ResolvedContext
    ) -> ContextPluginRuntimeView | None:
        return self.view if configuration == self.prepared else None


class _CurrentFilesystem(CurrentRunFilesystem):
    def __init__(self, runtime: WatchRuntime, coordinator: ContextAdmissionCoordinator):
        self.runtime = runtime
        self.coordinator = coordinator

    async def projection_held(self, run: RunRecord) -> ContextFilesystemProjection:
        self.coordinator.require_held()
        state = await self.runtime.snapshot(run.invocation.context_id)
        if run_by_id(state, run.invocation.run_id) != run:
            raise PermissionError("Watch fixture requires its actual Run")
        return self._roots(run.invocation.context_id, run.invocation.run_id)

    def context_projection_held(
        self, configuration: ResolvedContext
    ) -> ContextFilesystemProjection:
        self.coordinator.require_held()
        return self._roots(configuration.lineage[-1].context_id, None)

    def _roots(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ContextFilesystemProjection:
        roots = self.runtime.filesystem_roots(context_id, run_id)
        return ContextFilesystemProjection(
            context_id=context_id,
            run_id=run_id,
            workdir=roots.workspace,
            shared_root=roots.shared,
            user_root=roots.workspace,
            workspace_namespace=roots.workspace_namespace,
            workspace_owner_context_id=roots.workspace_owner_context_id,
            user_namespace=roots.workspace_namespace,
            user_owner_context_id=roots.workspace_owner_context_id,
        )


def file_watch_authority(runtime: WatchRuntime, root: Path) -> FileWatchAuthority:
    instance = instance_rows(settings=InstanceSettingsState())
    coordinator = ContextAdmissionCoordinator()
    return FileWatchAuthority(
        contexts=runtime,
        configurations=_CurrentPolicy(coordinator),
        coordinator=coordinator,
        filesystems=_CurrentFilesystem(runtime, coordinator),
        directories=ContextDirectories(
            instance_root=root, directory=lambda: instance.contexts
        ),
        instance=lambda: instance,
        profile=watch_storage_profile(root),
        approval_grants=HostApprovalGrants(),
    )
