"""Isolate canonical-source and Handle tests from unrelated external services.

Every unrelated crossing fails explicitly; this fixture proves no Host wiring.
"""

from collections.abc import Callable
from pathlib import Path

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_owned_operations import PluginOperation, SkillOperation
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.channel import ChannelSendIntent
from perdura.abi.plugin.resource import MediaType
from perdura.app.config.ports import ConfigStorage
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    ContextRuntimeView,
    ContextSnapshotPort,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.work_result_files import AgentSubmissionFiles, SubmissionFile
from perdura.contracts.dashboard.settings import ProviderOptionsCatalogView
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOperationServices,
)
from perdura.infra.runtime.file_watch_authority import FileWatchAuthority
from perdura.infra.runtime.sandbox.held_filesystem_view import NativeFilesystemViews
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.communication.message_commands import DirectDeliveryTarget
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    OccurredAt,
    ResourceId,
    RunId,
)

from helpers.native_run_communication import (
    FamilyContext,
    NoExternalInteraction,
    NoIMSessions,
)
from helpers.requester_approval import UnexpectedRequesterApprovalTargets
from helpers.watch_storage_profile import watch_storage_profile


class IsolatedPlugin:
    async def execute(
        self,
        *,
        operation: PluginOperation,
        arguments: JsonObject,
        caller: ContextCaller,
        filesystem_projection: ContextFilesystemProjection,
    ) -> JsonValue:
        raise AssertionError("This operation cannot invoke a Plugin")

    async def execute_skill(
        self, *, operation: SkillOperation, arguments: JsonObject, caller: ContextCaller
    ) -> JsonValue:
        raise AssertionError("This operation cannot invoke a Skill")

    async def submit_instance(self, command: Command) -> AppendReceipt:
        raise AssertionError("This operation cannot write Instance state")


class IsolatedPublication:
    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId:
        raise AssertionError("This operation cannot register a Resource")

    def materialize_path(self, resource_id: ResourceId) -> str:
        raise AssertionError("This operation cannot materialize a Resource")

    async def read_held(self, caller: ContextCaller, path: str) -> SubmissionFile:
        raise AssertionError("This operation cannot read a publication file")


class IsolatedConfig:
    @property
    def storage(self) -> ConfigStorage:
        raise AssertionError("This operation cannot read configuration storage")

    def provider_options_catalog(self) -> ProviderOptionsCatalogView:
        raise AssertionError("This operation cannot read provider options")


class IsolatedContextMessages:
    def __init__(self, state: ContextState) -> None:
        self.state = state

    def workspace_sender(self, caller: ContextCaller) -> None:
        # No workspace exists beside the isolated Context to restore.
        del caller

    async def send_channel(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
        delivery_targets: tuple[DirectDeliveryTarget, ...],
        expected_members: tuple[EndpointId, ...],
        source_files: AgentSubmissionFiles,
        native_request_flags: RequestFlags | None,
    ) -> JsonObject | None:
        del (
            intent,
            expected_owner,
            delivery_targets,
            expected_members,
            source_files,
            native_request_flags,
        )
        if any(
            item.source_context_id != caller.context_id
            for item in self.state.conversation_inputs
        ):
            raise AssertionError("This operation cannot send to a foreign Context")
        return None


class IsolatedRuntimeState:
    def __init__(self, family: FamilyContext) -> None:
        self.family = family

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != self.family.state.record.context_id:
            raise PermissionError("This fixture has no foreign Context")
        return self.family.state

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self.resident_state(context_id)


class IsolatedRuntimeMaterializer:
    async def ensure(self, configuration: ResolvedContext) -> None:
        raise AssertionError("Handle tests cannot open runtime services")

    def runtime_for(self, configuration: ResolvedContext) -> ContextRuntimeView:
        raise AssertionError("Handle tests cannot resolve runtime services")

    async def release_run(
        self, configuration: ResolvedContext, context_id: ContextId, run_id: RunId
    ) -> None:
        raise AssertionError("Handle tests cannot release runtime services")

    async def release_views(self, context_id: ContextId) -> None:
        raise AssertionError("Handle tests cannot release runtime views")


def file_watch_authority(
    *,
    contexts: ContextSnapshotPort,
    configurations: ContextRuntimeQueries,
    coordinator: ContextAdmissionCoordinator,
    directories: ContextDirectories,
    instance: Callable[[], InstanceState],
    views: NativeFilesystemViews,
) -> FileWatchAuthority:
    """Use the fixture's live state and actual source registries without substitutes."""
    return FileWatchAuthority(
        contexts=contexts,
        configurations=configurations,
        coordinator=coordinator,
        filesystems=CurrentRunFilesystem(
            contexts=contexts,
            configurations=configurations,
            coordinator=coordinator,
            directories=directories,
        ),
        directories=directories,
        instance=instance,
        views=views,
        profile=watch_storage_profile(directories.instance_root),
        approval_grants=HostApprovalGrants(),
    )


def isolated_run_services(
    state: ContextState,
    root: Path,
    backend: SecretOperationPort,
    *,
    coordinator: ContextAdmissionCoordinator | None = None,
) -> RunOperationServices:
    run = state.runs[-1]
    projection = ContextFilesystemProjection(
        context_id=state.record.context_id,
        run_id=run.invocation.run_id,
        workdir=root,
        workspace_access=FileAccess.READ_WRITE,
        shared_root=root / "shared",
        user_root=root,
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
    )
    profile = SandboxProfile(profile_id="isolated-operation")
    publication = IsolatedPublication()
    instance = InstanceState(settings=InstanceSettingsState())
    family = FamilyContext(state)
    snapshots = IsolatedRuntimeState(family)
    admission = (
        coordinator if coordinator is not None else ContextAdmissionCoordinator()
    )
    directories = ContextDirectories(
        instance_root=root, directory=lambda: instance.contexts
    )
    configurations = ContextRuntimeQueries(
        snapshots,
        coordinator=admission,
        defaults=ExecutionSettings(),
        materializer=IsolatedRuntimeMaterializer(),
    )
    file_sources = file_watch_authority(
        contexts=snapshots,
        configurations=configurations,
        coordinator=admission,
        directories=directories,
        instance=lambda: instance,
        views=NativeFilesystemViews(),
    )
    return RunOperationServices(
        requester_targets=UnexpectedRequesterApprovalTargets(),
        filesystem_projection=projection,
        file_sources=file_sources,
        plugin_agent=IsolatedPlugin(),
        resources=publication,
        submission_files=publication,
        interaction_support=NoExternalInteraction(),
        live_permissions=ContextLivePermissions(state.record.context_id, family),
        im_admission=NoIMSessions(),
        instance_state=lambda: instance,
        settings=SettingsUseCases(backend, IsolatedConfig()),
        context_messages=IsolatedContextMessages(state),
        public_base_url="",
        endpoint_limit=8,
        deliveries_per_minute=60,
        sandbox_profile=profile,
    )
