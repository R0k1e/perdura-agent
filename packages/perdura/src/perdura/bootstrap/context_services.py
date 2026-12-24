"""Capability-family composition for the application Host."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequirement,
    PluginBindingPermissionObject,
)
from perdura.abi.plugin.ui import PluginUiUnavailable
from perdura.app.channel_use_cases import ChannelUseCases
from perdura.app.code_run_queries import CodeRunQueries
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
    InteractionUseCases,
    SecretInteractionApplicationService,
    SecretInteractionUseCases,
)
from perdura.app.memory_queries import MemoryApplicationService, MemoryQueries
from perdura.app.open_model_requests import OpenModelRequests
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.context_secrets import (
    ConfiguredContextSecretResolvers,
    SameRunSecretWrites,
)
from perdura.app.settings_use_cases import remember_always_allow
from perdura.app.workspace_folder import WorkspaceFolderPolicy
from perdura.bootstrap.host_services import HostServices
from perdura.bootstrap.instance_plugin_services import InstancePluginServices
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
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.infra.plugin.message_definition_package import (
    ResourcePluginPackageReader,
    StoredPluginMessageDeclarationReader,
)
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
from perdura.infra.runtime.execution.task_environment_cache import protected_storage
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.infra.runtime.local_file_opener import SystemLocalFileOpener
from perdura.infra.runtime.plugin_ui import DashboardPluginUi
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.messages import ProviderTarget
from perdura.kernel.context.state import ContextState
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.kernel.resource.definitions import ResourceCommandDependencies
from perdura.kernel.resource.models import ResourceRecord, ResourceScope, ResourceState
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    PluginName,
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
    activity: ContextActivityQueries
    inbound_workspaces: InboundWorkspaces


@dataclass(frozen=True)
class ContextOwners:
    """The Context actors and the authorities that admit work to them."""

    actors: ContextSupervisor
    admission: ContextAdmissionCoordinator
    configurations: ContextRuntimeQueries
    transports: ContextTransportPreparation
    commands: ContextCommandAdmission
    open_requests: OpenModelRequests


def compose_context_packages(
    host: HostServices,
    runtime: InstanceLifecycle,
    plugins: PluginUseCases,
    *,
    resident_state: Callable[[ContextId], ContextState],
) -> ContextPluginRuntime:
    def workspace_authored(binding: PluginBinding) -> bool:
        stored = runtime.state.plugins.package(binding.name, binding.version)
        return (
            stored is not None
            and stored.content_digest == binding.content_digest
            and stored.admitted_for is not None
        )

    return ContextPluginRuntime(
        registry=host.registry,
        context_factory=host.plugin_context_factory,
        dispatcher_factory=VFSDispatcher,
        cleanup_timeout_seconds=host.shutdown_deadline,
        stop_clock=host.shutdown_clock,
        resolve_package=partial(plugins.exact_pinned_package, runtime),
        workspace_authored=workspace_authored,
        package_roots=host.package_roots,
        secret_resolvers=lambda configuration: ConfiguredContextSecretResolvers(
            configuration,
            host.secret_backend,
            SameRunSecretWrites(
                resident_state,
                host.secret_backend,
            ),
        ),
    )


async def compose_context_owners(
    host: HostServices,
    runtime: InstanceLifecycle,
    plugins: PluginUseCases,
    context_packages: ContextPluginRuntime,
) -> ContextOwners:
    open_requests = OpenModelRequests()

    def delivery_policies(
        provider: str, *, state: BaseModel, target: ProviderTarget
    ) -> DeliveryPolicy:
        return context_transports(provider, state=state, target=target)

    context_artifacts = NativeContextArtifactsFactory(
        message_declarations=StoredPluginMessageDeclarationReader(host.package_roots),
        instance_state=lambda: runtime.state,
        instance_package_reader=ResourcePluginPackageReader(
            state_selector=instance_resource_state,
            store=ContentAddressedResourceStore(
                instance_resources_root(host.instance_root)
            ),
            scope=ResourceScope.INSTANCE,
        ),
        builtin_package_identities=host.builtin_identities,
        builtin_definitions=host.builtin_context_artifacts.definitions,
        builtin_presentations=host.builtin_context_artifacts.presentations,
        resource_dependencies=ResourceCommandDependencies(
            state_selector=_context_resource_state,
            integrity_validator=partial(_verify_context_resource, host.instance_root),
        ),
        execution_config=host.bootstrap.runtime.execution,
        delivery_policies=delivery_policies,
        open_request=open_requests,
        skill_is_effective=lambda configuration, plugin, name: any(
            item.plugin_name == plugin and item.declaration.name == name
            for item in plugins.effective_skills(runtime, configuration=configuration)
        ),
    )
    contexts = ContextSupervisor(
        diagnostics=host.diagnostics,
        instance_root=host.instance_root,
        activity=host.activity,
        directory=lambda: runtime.state.contexts,
        artifacts=context_artifacts,
        clock=runtime.command_time,
        mailbox_capacity=host.bootstrap.runtime.mailbox_queue_maxsize,
        command_timeout_seconds=host.bootstrap.runtime.execution.runtime_operation_timeout_seconds,
        shutdown_timeout_seconds=host.shutdown_deadline,
        stop_clock=host.shutdown_clock,
    )
    context_admission = ContextAdmissionCoordinator()
    context_configurations = ContextRuntimeQueries(
        contexts,
        coordinator=context_admission,
        defaults=lambda: instance_execution_settings_with_origin(
            runtime.state.settings,
            code_program_timeout_seconds=host.bootstrap.runtime.execution.runtime_operation_timeout_seconds,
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
            run, registry=host.registry, catalog=runtime.state.plugins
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
        app_commands=host.app_commands,
        query=context_configurations,
        coordinator=context_admission,
        authorize=authorize_plugin_ui,
        app_data_dir=partial(context_app_data_dir, host.instance_root),
    )
    await context_packages.bind_plugin_ui(plugin_ui)
    host.driver_registry.bind_plugin_ui_resolver(plugin_ui)
    context_transports = ContextTransportPreparation(
        instance_state=lambda: runtime.state,
        instance_policies=host.registry.resolve_delivery_policy,
        targets=ContextDeliveryTargets(contexts),
        configurations=context_configurations,
        coordinator=context_admission,
    )
    context_commands = ContextCommandAdmission(
        actors=contexts,
        coordinator=context_admission,
        transports=context_transports,
    )
    return ContextOwners(
        actors=contexts,
        admission=context_admission,
        configurations=context_configurations,
        transports=context_transports,
        commands=context_commands,
        open_requests=open_requests,
    )


def workspace_folder_policy(instance_dir: Path) -> WorkspaceFolderPolicy:
    """The one folder rule every workspace creation plane admits a folder by."""

    return WorkspaceFolderPolicy(
        instance_root=instance_dir,
        protected_storage_roots=protected_storage(instance_dir),
        host_home=Path.home(),
    )


def compose_context_services(
    host: HostServices,
    runtime: InstanceLifecycle,
    instance: InstancePluginServices,
    owners: ContextOwners,
    memory_runtimes: MemoryRuntimes,
) -> ContextServices:
    resources = ContextResourceServices(
        host.instance_root, owners.actors, runtime.new_deadline
    )
    folders = workspace_folder_policy(host.instance_root)
    observer_quarantine = ObserverQuarantine()
    register_host_data_plane_declarations(host.registry, memory=memory_runtimes)
    context_reads = LocalOperatorContextReads(
        instance=runtime,
        contexts=owners.actors,
        configurations=owners.configurations,
        bindings=host.registry,
    )
    context_memory = MemoryQueries(
        LocalContextMemoryReads(
            context_reads,
            configurations=owners.configurations,
            memory=memory_runtimes,
            directories=owners.actors.directories,
        )
    )
    code_runs = CodeRunQueries(context_reads, clock=runtime.command_time)
    context_results = ContextResultQueries(context_reads, clock=runtime.command_time)
    context_access = LocalContextFileRuntime(
        instance=runtime,
        contexts=owners.actors,
        reads=context_reads,
        configurations=owners.configurations,
        coordinator=owners.admission,
        commands=owners.commands,
        resources=resources,
        deadline=runtime.new_deadline,
    )
    context_files = FileUseCases(
        runtime=context_access,
        clock=runtime.command_time,
        backend_files=LocalBackendFileAccess(
            instance_dir=host.instance_root, opener=SystemLocalFileOpener()
        ),
    )
    inbound_workspaces = InboundWorkspaces(
        coordinator=owners.admission,
        contexts=owners.actors,
        commands=owners.commands,
        lineage_for_held=owners.configurations.lineage_for_held,
        directory=lambda: runtime.state.contexts,
        clock=runtime.command_time,
        deadline=runtime.new_deadline,
    )
    library = ContextHostRuntime(
        runtime,
        owners.actors,
        resources,
        runtime.new_deadline,
        host.instance_root,
        owners.commands,
        owners.transports,
        ContextConversationDispatcher(
            definitions=lambda context_id: owners.actors.artifacts_for(
                context_id
            ).message_definitions,
            resources=resources,
            execution_config=host.bootstrap.runtime.execution,
            contexts=owners.actors,
            commands=owners.commands,
            configurations=owners.configurations,
            coordinator=owners.admission,
            deadline=runtime.new_deadline,
            reopening=inbound_workspaces,
        ),
    )
    export_reads = ContextExportReads(port=library, coordinator=owners.admission)
    context_exports = ContextExports(context_access, exports=export_reads)
    context_channels = ChannelUseCases(
        context_access,
        reopen_reclaimed=ReclaimedWorkspaceMessages(context_access),
    )
    context_search = DashboardSearchUseCases(
        DashboardSearchSources(context_reads, files=context_files)
    )

    async def authorize_provision(parent: ContextId | None) -> None:
        if parent is not None:
            await owners.configurations.require_context_access_held(parent)

    provisioner = ContextProvisioningService(
        LocalContextProvisioning(
            instance=runtime,
            contexts=owners.actors,
            authorize=authorize_provision,
            clock=runtime.command_time,
        ),
        coordinator=owners.admission,
    )

    activity = ContextActivityQueries(
        LocalContextActivityReads(
            contexts=owners.actors,
            coordinator=owners.admission,
            reads=context_reads,
        )
    )
    context_service = ContextUseCases(
        ContextDashboardQueries(
            context_reads,
            clock=runtime.command_time,
            result_queries=context_results,
            work_handoffs=library.conversations.personal_request_delegations,
            activity_queries=activity,
            read_operation=context_reads.read_operation,
            read_step=context_reads.read_replay_step,
            receipt_work=context_reads.read_receipt_work,
            receipt_buckets=context_reads.read_receipt_buckets,
            receipt_positions=context_reads.receipt_message_positions,
            observers_stopped=observer_quarantine.reason,
            redact_failure=partial(redact_instance_text, host.instance_root),
            dashboard_seen=lambda: runtime.state.dashboard_seen,
            read_model_prices=lambda: read_configured_model_prices(
                runtime.state.settings, host.registry.resolve_provider_capability
            ),
            inference_diagnostic=host.diagnostics.latest_inference_record,
            native_inference_diagnostic=host.diagnostics.latest_native_inference_record,
            read_run=owners.actors.read_run,
            read_inference_configuration=owners.actors.read_inference_configuration,
        ),
        runtime=context_access,
        provisioning=provisioner,
        conversations=library.conversations,
        folders=folders,
        reopen_reclaimed=ReclaimedWorkspaceMessages(context_access),
    )
    execution_access = LocalContextExecutionAccess(
        instance_root=host.instance_root,
        contexts=owners.actors,
        commands=owners.commands,
        configurations=owners.configurations,
        coordinator=owners.admission,
        deadline=runtime.new_deadline,
    )
    context_plugins = ContextPluginUseCases(
        context_access,
        configurations=owners.configurations,
        plugins=instance.plugins,
        settings=instance.settings,
        config=host.config,
        secret_backend=host.secret_backend,
        agent_access=execution_access,
    )
    instance.setup_plugin_configs.bind_context_continuation(
        context_plugins.configure_im_setup_continuation
    )
    instance.setup_plugin_configs.bind_operator_setup(
        context_plugins.admit_operator_im_setup,
        context_plugins.configure_operator_im_setup,
    )
    execution_authorities = compose_context_execution_authorities(
        instance_root=host.instance_root,
        instance=lambda: runtime.state,
        contexts=owners.actors,
        commands=owners.commands,
        configurations=owners.configurations,
        coordinator=owners.admission,
        access=execution_access,
        operator=context_access,
        reads=context_reads,
        provisioning=provisioner,
        resources=resources,
        exports=export_reads,
        plugins=context_plugins,
        instance_plugins=instance.plugins,
        instance_runtime=runtime,
        backend_changed=context_channels.invalidate_backend,
        settings=instance.settings,
        secret_backend=host.secret_backend,
        dashboard_url=host.dashboard_url,
        memory=memory_runtimes,
        profile=instance.sandbox_profile,
        residency=host.bootstrap.runtime.residency,
        folders=folders,
        clock=runtime.command_time,
        deadline=runtime.new_deadline,
        approval_grants=host.approval_grants,
    )
    return ContextServices(
        open_requests=owners.open_requests,
        service=context_service,
        configurations=owners.configurations,
        actors=owners.actors,
        admission=owners.admission,
        files=context_files,
        runtime=library,
        channels=context_channels,
        interactions=InteractionUseCases(
            context_access,
            approval_grants=host.approval_grants,
            reopen_reclaimed=ReclaimedWorkspaceMessages(context_access),
            remember_always=lambda entries, seed: remember_always_allow(
                runtime, entries, seed=seed
            ),
        ),
        secret_interactions=SecretInteractionUseCases(
            context_access, instance.settings
        ),
        events=EventUseCases(
            context_access, public_base_url=host.bootstrap.public_base_url
        ),
        settings=ContextSettingsUseCases(
            context_access, host.config, settings=instance.settings
        ),
        plugins=context_plugins,
        search=context_search,
        memory=context_memory,
        code_runs=code_runs,
        memory_runtimes=memory_runtimes,
        lifecycle=ContextLifecycleUseCases(
            context_access,
            wait_timeout_seconds=host.bootstrap.runtime.execution.runtime_operation_timeout_seconds,
        ),
        exports=context_exports,
        execution_authorities=execution_authorities,
        observer_quarantine=observer_quarantine,
        activity=activity,
        inbound_workspaces=inbound_workspaces,
    )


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
