"""Capability-family composition for the application Host."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from time import time

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequirement,
    PluginBindingPermissionObject,
)
from perdura.abi.plugin.ui import PluginUiUnavailable
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.app.app_command_ports import AppCommandDispatcher
from perdura.app.channel_use_cases import ChannelUseCases
from perdura.app.code_run_queries import CodeRunQueries
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.config.service import ConfigService
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_builtin_upgrade import settled_run_configuration
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_export_reads import ContextExportReads
from perdura.app.context_exports import ContextExports
from perdura.app.context_lifecycle_use_cases import (
    ContextLifecycleUseCases,
    ReclaimedWorkspaceMessages,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_result_queries import ContextResultQueries
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.context_settings_use_cases import ContextSettingsUseCases
from perdura.app.context_transport_preparation import ContextTransportPreparation
from perdura.app.context_use_cases import ContextUseCases
from perdura.app.dashboard_search import DashboardSearchUseCases
from perdura.app.dashboard_search_sources import DashboardSearchSources
from perdura.app.event_use_cases import EventUseCases
from perdura.app.file_use_cases import FileUseCases
from perdura.app.inbound_workspace_delivery import InboundWorkspaces
from perdura.app.interaction_use_cases import (
    InteractionApplicationService,
    SecretInteractionApplicationService,
)
from perdura.app.memory_queries import MemoryApplicationService, MemoryQueries
from perdura.app.open_model_requests import OpenModelRequests
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.context_secrets import (
    ConfiguredContextSecretResolvers,
    SameRunSecretWrites,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.setup_config_binding import SetupPluginConfigs
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.workspace_folder import WorkspaceFolderPolicy
from perdura.infra.coderun.execution_authorities import (
    ContextExecutionAuthorities,
    compose_context_execution_authorities,
)
from perdura.infra.diagnostics.redaction import redact_instance_text
from perdura.infra.persistence.context.layout import (
    context_app_data_dir,
    context_resources_root,
)
from perdura.infra.persistence.fs.backend_files import LocalBackendFileAccess
from perdura.infra.persistence.instance.store_layout import instance_resources_root
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.infra.plugin.install import PluginContextFactory
from perdura.infra.plugin.message_definition_package import (
    BuiltinPluginPackageIdentity,
    LoadedPluginMessageArtifacts,
    ResourcePluginPackageReader,
    StoredPluginMessageDeclarationReader,
)
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.plugin.runtime_artifacts import instance_resource_state
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.config.model_price import read_configured_model_prices
from perdura.infra.runtime.context_activity_reads import LocalContextActivityReads
from perdura.infra.runtime.context_artifacts import NativeContextArtifactsFactory
from perdura.infra.runtime.context_delivery_targets import ContextDeliveryTargets
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_files import LocalContextFileRuntime
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.context_memory_reads import LocalContextMemoryReads
from perdura.infra.runtime.context_observer_supervisor import ObserverQuarantine
from perdura.infra.runtime.context_provisioning import LocalContextProvisioning
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.data_plane_resolution import (
    register_host_data_plane_declarations,
)
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.execution.sandbox_launch import RunSandboxProfileResolver
from perdura.infra.runtime.execution.task_environment_cache import protected_storage
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.infra.runtime.local_file_opener import SystemLocalFileOpener
from perdura.infra.runtime.plugin_ui import DashboardPluginUi
from perdura.infra.runtime.registration import (
    RuntimeDriverRegistry,
)
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.messages import ProviderTarget
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.kernel.resource.definitions import ResourceCommandDependencies
from perdura.kernel.resource.models import ResourceRecord, ResourceScope, ResourceState
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
)
from pydantic import BaseModel


@dataclass(frozen=True)
class ContextServices:
    service: ContextUseCases
    configurations: ContextRuntimeQueries
    actors: ContextSupervisor
    admission: ContextAdmissionCoordinator
    files: FileUseCases
    runtime: ContextHostRuntime
    channels: ChannelUseCases
    interactions: InteractionApplicationService
    secret_interactions: SecretInteractionApplicationService
    events: EventUseCases
    settings: ContextSettingsUseCases
    plugins: ContextPluginUseCases
    search: DashboardSearchUseCases
    memory: MemoryApplicationService
    code_runs: CodeRunQueries
    memory_runtimes: MemoryRuntimes
    lifecycle: ContextLifecycleUseCases
    exports: ContextExports
    execution_authorities: ContextExecutionAuthorities
    observer_quarantine: ObserverQuarantine
    open_requests: OpenModelRequests


async def open_context_packages(
    *,
    resources: AsyncExitStack,
    registry: PluginRegistry,
    plugin_context_factory: PluginContextFactory,
    bootstrap: FinalBootstrapConfig,
    shutdown_deadline: float,
    shutdown_clock: SharedStopClock | None = None,
    plugins: PluginUseCases,
    runtime: InstanceLifecycle,
    package_roots: PluginPackageRootStore,
    secret_backend: SecretOperationBackend,
    resident_state: Callable[[ContextId], ContextState],
) -> ContextPluginRuntime:
    def workspace_authored(binding: PluginBinding) -> bool:
        stored = runtime.state.plugins.package(binding.name, binding.version)
        return (
            stored is not None
            and stored.content_digest == binding.content_digest
            and stored.admitted_for is not None
        )

    context_packages = await resources.enter_async_context(
        ContextPluginRuntime(
            registry=registry,
            context_factory=plugin_context_factory,
            dispatcher_factory=VFSDispatcher,
            cleanup_timeout_seconds=shutdown_deadline,
            stop_clock=shutdown_clock,
            resolve_package=partial(plugins.exact_pinned_package, runtime),
            workspace_authored=workspace_authored,
            package_roots=package_roots,
            secret_resolvers=lambda configuration: ConfiguredContextSecretResolvers(
                configuration,
                secret_backend,
                SameRunSecretWrites(
                    resident_state,
                    secret_backend,
                ),
            ),
        )
    )
    return context_packages


async def compose_context_owners(
    *,
    app_commands: AppCommandDispatcher,
    package_roots: PluginPackageRootStore,
    runtime: InstanceLifecycle,
    config: ConfigService,
    builtin_package_identities: frozenset[BuiltinPluginPackageIdentity],
    builtin_context_artifacts: LoadedPluginMessageArtifacts,
    bootstrap: FinalBootstrapConfig,
    plugins: PluginUseCases,
    activity: LogAdvanceHub,
    shutdown_deadline: float,
    shutdown_clock: SharedStopClock | None = None,
    context_packages: ContextPluginRuntime,
    registry: PluginRegistry,
    driver_registry: RuntimeDriverRegistry,
    diagnostics: RuntimeDiagnosticSink,
    open_requests: OpenModelRequests,
) -> tuple[
    ContextSupervisor,
    ContextAdmissionCoordinator,
    ContextRuntimeQueries,
    ContextTransportPreparation,
    ContextCommandAdmission,
]:
    def delivery_policies(
        provider: str, *, state: BaseModel, target: ProviderTarget
    ) -> DeliveryPolicy:
        return context_transports(provider, state=state, target=target)

    context_artifacts = NativeContextArtifactsFactory(
        message_declarations=StoredPluginMessageDeclarationReader(package_roots),
        instance_state=lambda: runtime.state,
        instance_package_reader=ResourcePluginPackageReader(
            state_selector=instance_resource_state,
            store=ContentAddressedResourceStore(
                instance_resources_root(config.instance_dir)
            ),
            scope=ResourceScope.INSTANCE,
        ),
        builtin_package_identities=builtin_package_identities,
        builtin_definitions=builtin_context_artifacts.definitions,
        builtin_presentations=builtin_context_artifacts.presentations,
        resource_dependencies=ResourceCommandDependencies(
            state_selector=_context_resource_state,
            integrity_validator=partial(_verify_context_resource, config.instance_dir),
        ),
        execution_config=bootstrap.runtime.execution,
        delivery_policies=delivery_policies,
        open_request=open_requests,
        skill_is_effective=lambda configuration, plugin, name: any(
            item.plugin_name == plugin and item.declaration.name == name
            for item in plugins.effective_skills(runtime, configuration=configuration)
        ),
    )
    contexts = ContextSupervisor(
        diagnostics=diagnostics,
        instance_root=config.instance_dir,
        activity=activity,
        directory=lambda: runtime.state.contexts,
        artifacts=context_artifacts,
        clock=lambda: OccurredAt(time()),
        mailbox_capacity=bootstrap.runtime.mailbox_queue_maxsize,
        command_timeout_seconds=bootstrap.runtime.execution.runtime_operation_timeout_seconds,
        shutdown_timeout_seconds=shutdown_deadline,
        stop_clock=shutdown_clock,
    )
    context_admission = ContextAdmissionCoordinator()
    context_configurations = ContextRuntimeQueries(
        contexts,
        coordinator=context_admission,
        defaults=lambda: instance_execution_settings_with_origin(
            runtime.state.settings,
            code_program_timeout_seconds=bootstrap.runtime.execution.runtime_operation_timeout_seconds,
            sandbox=runtime.configured_sandbox,
            approval=runtime.configured_approval,
            network=runtime.configured_network,
            plugin_configurations=runtime.state.plugins.configurations,
            core_bindings=tuple(
                binding
                for binding in runtime.state.plugins.bindings
                if binding.name in CORE_PLUGINS
            ),
        ),
        materializer=context_packages,
        security=runtime.host_security,
        security_stamp=lambda: runtime.state.settings,
        read_run=contexts.read_run,
        read_inference_configuration=contexts.read_inference_configuration,
        settled_run=lambda run: settled_run_configuration(
            run, registry=registry, catalog=runtime.state.plugins
        ),
    )

    async def authorize_plugin_ui(
        context_id: ContextId, name: PluginName, level: PermissionLevel
    ) -> None:
        requirement = PermissionRequirement(
            object=PluginBindingPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                context_id=context_id,
                package_name=str(name),
            ),
            level=level,
        )
        try:
            decision = await ContextLivePermissions(
                context_id, context_configurations
            ).resolve((requirement,))
        except (ContextAccessDenied, PermissionError, LookupError) as error:
            raise PluginUiUnavailable("Plugin UI Context is unavailable") from error
        if decision.structural or not decision.permits_effect:
            raise PluginUiUnavailable("Plugin UI permission is unavailable")

    plugin_ui = DashboardPluginUi(
        app_commands=app_commands,
        query=context_configurations,
        coordinator=context_admission,
        authorize=authorize_plugin_ui,
        app_data_dir=partial(context_app_data_dir, config.instance_dir),
    )
    await context_packages.bind_plugin_ui(plugin_ui)
    driver_registry.bind_plugin_ui_resolver(plugin_ui)
    context_transports = ContextTransportPreparation(
        instance_state=lambda: runtime.state,
        instance_policies=registry.resolve_delivery_policy,
        targets=ContextDeliveryTargets(contexts),
        configurations=context_configurations,
        coordinator=context_admission,
    )
    context_commands = ContextCommandAdmission(
        actors=contexts,
        coordinator=context_admission,
        transports=context_transports,
    )
    return (
        contexts,
        context_admission,
        context_configurations,
        context_transports,
        context_commands,
    )


def compose_context_reads(
    *,
    registry: PluginRegistry,
    memory_runtimes: MemoryRuntimes,
    runtime: InstanceLifecycle,
    contexts: ContextSupervisor,
    context_configurations: ContextRuntimeQueries,
    config: ConfigService,
) -> tuple[
    LocalOperatorContextReads, MemoryQueries, CodeRunQueries, ContextResultQueries
]:
    register_host_data_plane_declarations(registry, memory=memory_runtimes)
    context_reads = LocalOperatorContextReads(
        instance=runtime,
        contexts=contexts,
        configurations=context_configurations,
        bindings=registry,
    )
    context_memory = MemoryQueries(
        LocalContextMemoryReads(
            context_reads,
            configurations=context_configurations,
            memory=memory_runtimes,
            directories=contexts.directories,
        )
    )
    code_runs = CodeRunQueries(context_reads, clock=lambda: OccurredAt(time()))
    context_results = ContextResultQueries(
        context_reads, clock=lambda: OccurredAt(time())
    )
    return (context_reads, context_memory, code_runs, context_results)


def compose_context_file_services(
    *,
    runtime: InstanceLifecycle,
    contexts: ContextSupervisor,
    context_reads: LocalOperatorContextReads,
    context_configurations: ContextRuntimeQueries,
    context_admission: ContextAdmissionCoordinator,
    context_commands: ContextCommandAdmission,
    config: ConfigService,
    context_deadline: Callable[[], LocalDeadline],
    plugins: PluginUseCases,
    context_transports: ContextTransportPreparation,
    bootstrap: FinalBootstrapConfig,
) -> tuple[
    LocalContextFileRuntime,
    ContextHostRuntime,
    ContextExportReads,
    ContextExports,
    FileUseCases,
    ChannelUseCases,
    DashboardSearchUseCases,
]:
    context_access = LocalContextFileRuntime(
        instance=runtime,
        contexts=contexts,
        reads=context_reads,
        configurations=context_configurations,
        coordinator=context_admission,
        commands=context_commands,
        resources=ContextResourceServices(
            config.instance_dir, contexts, context_deadline
        ),
        deadline=context_deadline,
    )
    context_files = FileUseCases(
        runtime=context_access,
        clock=lambda: OccurredAt(time()),
        backend_files=LocalBackendFileAccess(
            instance_dir=config.instance_dir, opener=SystemLocalFileOpener()
        ),
    )
    library = ContextHostRuntime(
        runtime,
        contexts,
        ContextResourceServices(config.instance_dir, contexts, context_deadline),
        context_deadline,
        config.instance_dir,
        context_commands,
        context_transports,
        ContextConversationDispatcher(
            definitions=lambda context_id: contexts.artifacts_for(
                context_id
            ).message_definitions,
            resources=ContextResourceServices(
                config.instance_dir, contexts, context_deadline
            ),
            execution_config=bootstrap.runtime.execution,
            contexts=contexts,
            commands=context_commands,
            configurations=context_configurations,
            coordinator=context_admission,
            deadline=context_deadline,
            reopening=InboundWorkspaces(
                coordinator=context_admission,
                contexts=contexts,
                commands=context_commands,
                lineage_for_held=context_configurations.lineage_for_held,
                directory=lambda: runtime.state.contexts,
                clock=runtime.command_time,
                deadline=context_deadline,
            ),
        ),
    )
    export_reads = ContextExportReads(port=library, coordinator=context_admission)
    context_exports = ContextExports(context_access, exports=export_reads)
    context_channels = ChannelUseCases(
        context_access,
        reopen_reclaimed=ReclaimedWorkspaceMessages(context_access),
    )
    context_search = DashboardSearchUseCases(
        DashboardSearchSources(context_reads, files=context_files)
    )
    return (
        context_access,
        library,
        export_reads,
        context_exports,
        context_files,
        context_channels,
        context_search,
    )


def workspace_folder_policy(instance_dir: Path) -> WorkspaceFolderPolicy:
    """The one folder rule every workspace creation plane admits a folder by."""

    return WorkspaceFolderPolicy(
        instance_root=instance_dir,
        protected_storage_roots=protected_storage(instance_dir),
        host_home=Path.home(),
    )


def compose_context_execution_services(
    *,
    conversations: ContextConversationDispatcher,
    context_configurations: ContextRuntimeQueries,
    observer_quarantine: ObserverQuarantine,
    runtime: InstanceLifecycle,
    contexts: ContextSupervisor,
    context_admission: ContextAdmissionCoordinator,
    context_reads: LocalOperatorContextReads,
    context_results: ContextResultQueries,
    context_access: LocalContextFileRuntime,
    config: ConfigService,
    context_commands: ContextCommandAdmission,
    context_deadline: Callable[[], LocalDeadline],
    plugins: PluginUseCases,
    settings: SettingsUseCases,
    secret_backend: SecretOperationBackend,
    setup_plugin_configs: SetupPluginConfigs,
    export_reads: ContextExportReads,
    registry: PluginRegistry,
    memory_runtimes: MemoryRuntimes,
    sandbox_profile: RunSandboxProfileResolver,
    bootstrap: FinalBootstrapConfig,
    dashboard_url: str,
    approval_grants: HostApprovalGrants,
    backend_changed: Callable[[], None],
    inference_diagnostic: Callable[[ContextId, RunId], RuntimeDiagnosticRecord | None],
    native_inference_diagnostic: Callable[
        [ContextId, OperationId], RuntimeDiagnosticRecord | None
    ],
) -> tuple[
    ContextProvisioningService,
    ContextUseCases,
    ContextPluginUseCases,
    ContextExecutionAuthorities,
]:
    async def authorize_provision(parent: ContextId | None) -> None:
        if parent is not None:
            await context_configurations.require_context_access_held(parent)

    provisioner = ContextProvisioningService(
        LocalContextProvisioning(
            instance=runtime,
            contexts=contexts,
            authorize=authorize_provision,
            clock=lambda: OccurredAt(time()),
        ),
        coordinator=context_admission,
    )

    context_service = ContextUseCases(
        ContextDashboardQueries(
            context_reads,
            clock=lambda: OccurredAt(time()),
            result_queries=context_results,
            work_handoffs=conversations.personal_request_delegations,
            activity_queries=ContextActivityQueries(
                LocalContextActivityReads(
                    contexts=contexts,
                    coordinator=context_admission,
                    reads=context_reads,
                )
            ),
            read_operation=context_reads.read_operation,
            read_step=context_reads.read_replay_step,
            receipt_work=context_reads.read_receipt_work,
            receipt_buckets=context_reads.read_receipt_buckets,
            receipt_positions=context_reads.receipt_message_positions,
            observers_stopped=observer_quarantine.reason,
            redact_failure=partial(redact_instance_text, config.instance_dir),
            dashboard_seen=lambda: runtime.state.dashboard_seen,
            read_model_prices=lambda: read_configured_model_prices(
                runtime.state.settings, registry.resolve_provider_capability
            ),
            inference_diagnostic=inference_diagnostic,
            native_inference_diagnostic=native_inference_diagnostic,
            read_run=contexts.read_run,
            read_inference_configuration=contexts.read_inference_configuration,
        ),
        runtime=context_access,
        provisioning=provisioner,
        conversations=conversations,
        folders=workspace_folder_policy(config.instance_dir),
        reopen_reclaimed=ReclaimedWorkspaceMessages(context_access),
    )
    execution_access = LocalContextExecutionAccess(
        instance_root=config.instance_dir,
        contexts=contexts,
        commands=context_commands,
        configurations=context_configurations,
        coordinator=context_admission,
        deadline=context_deadline,
    )
    context_plugins = ContextPluginUseCases(
        context_access,
        configurations=context_configurations,
        plugins=plugins,
        settings=settings,
        config=config,
        secret_backend=secret_backend,
        agent_access=execution_access,
    )
    setup_plugin_configs.bind_context_continuation(
        context_plugins.configure_im_setup_continuation
    )
    setup_plugin_configs.bind_operator_setup(
        context_plugins.admit_operator_im_setup,
        context_plugins.configure_operator_im_setup,
    )
    execution_authorities = compose_context_execution_authorities(
        instance_root=config.instance_dir,
        instance=lambda: runtime.state,
        contexts=contexts,
        commands=context_commands,
        configurations=context_configurations,
        coordinator=context_admission,
        access=execution_access,
        operator=context_access,
        reads=context_reads,
        provisioning=provisioner,
        resources=ContextResourceServices(
            config.instance_dir, contexts, context_deadline
        ),
        exports=export_reads,
        plugins=context_plugins,
        instance_plugins=plugins,
        instance_runtime=runtime,
        backend_changed=backend_changed,
        settings=settings,
        secret_backend=secret_backend,
        dashboard_url=dashboard_url,
        memory=memory_runtimes,
        profile=sandbox_profile,
        residency=bootstrap.runtime.residency,
        folders=workspace_folder_policy(config.instance_dir),
        clock=lambda: OccurredAt(time()),
        deadline=context_deadline,
        approval_grants=approval_grants,
    )
    return (provisioner, context_service, context_plugins, execution_authorities)


def _context_resource_state(state: BaseModel, scope: ResourceScope) -> ResourceState:
    if not isinstance(state, ContextState) or scope is not ResourceScope.CONTEXT:
        raise ValueError("Context Resource command selected another owner")
    return state.resources


def _verify_context_resource(
    instance_root: Path, record: ResourceRecord, state: BaseModel
) -> bool:
    if not isinstance(state, ContextState):
        raise ValueError("Context Resource integrity requires Context state")
    return ContentAddressedResourceStore(
        context_resources_root(instance_root, state.record.context_id)
    ).verify(record)
