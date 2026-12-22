"""Acquire one Run's effective transport and Python execution residency."""

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import HostExecutionSnapshot
from perdura.abi.execution.sandbox import IZmqHub
from perdura.abi.plugin.email import EmailConnectionLifecyclePort, EmailOperationPort
from perdura.abi.plugin.gateway import GatewaySessionLifecyclePort, IMOperationPort
from perdura.abi.plugin.runtime_settings import PackageMcpServer
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_agent_use_cases import PluginAgentUseCasesPort
from perdura.app.plugin_host.runtime_config_binding import (
    RunRuntimeConfigResolverFactory,
)
from perdura.app.prepared_communication_targets import CurrentRequesterApprovalTargets
from perdura.app.secret_operations import SecretOperationPort
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.bootstrap.context_execution_services import ContextExecutionAuthorities
from perdura.bootstrap.context_inference import ContextStepInputProviderFactory
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_root,
)
from perdura.infra.plugin.run_bound_capabilities import (
    RunBoundCapabilities,
    RunPluginArtifactProvisioner,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.context_live_permissions import (
    RunLivePermissionFactory,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.live_step_context import (
    PackageMcpServerResolver,
)
from perdura.infra.runtime.execution.memory_runtimes import (
    MemoryRuntimeResolver,
    MemoryRuntimes,
)
from perdura.infra.runtime.execution.network_routes import (
    RunSessionNetworkRouteResolver,
)
from perdura.infra.runtime.execution.process_environment_preparation import (
    capture_startup_task_dotenv,
)
from perdura.infra.runtime.execution.production_factories import (
    DirectVfsSyscallExecutorFactory,
)
from perdura.infra.runtime.execution.python_runtime_composition import (
    ProductionPythonRuntimeFactoryBuilder,
)
from perdura.infra.runtime.execution.run_communication_operations import (
    RunIMAdmission,
)
from perdura.infra.runtime.execution.run_gateway_session_admission import (
    GatewaySessionAdmission,
    run_gateway_session_admission,
)
from perdura.infra.runtime.execution.run_owned_operation_factory import (
    NativeRunOwnedOperationBuilderFactory,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.execution.sandbox_launch import (
    LiveSandboxLaunchConfigFactory,
)
from perdura.infra.runtime.execution.sandbox_tool_surface import (
    ProductionRunToolSurfaceResolver,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.infra.runtime.runtime_observer import NamespaceGenerationObservation
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.spare_sandbox import SpareSandboxProcesses
from perdura.infra.telemetry.otel import CompletionCaptureConfig
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.profile_config import (
    SystemRuntimeConfig,
    model_streams_completion,
)
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.primitive.identities import ContextId, OccurredAt


@dataclass(frozen=True)
class ContextPythonRuntimeFactory:
    approval_grants: HostApprovalGrants
    instance_root: Path
    contexts: ContextSupervisor
    configurations: ContextRuntimeQueries
    coordinator: ContextAdmissionCoordinator
    authorities: ContextExecutionAuthorities
    bootstrap: FinalBootstrapConfig
    security: SecurityConfig
    inference: Callable[[], SystemRuntimeConfig]
    secret_values: Callable[[], Mapping[str, str]]
    active_model_metadata: Callable[[str], SelectedProviderModelMetadata | None]
    secret_backend: SecretOperationPort
    settings: SettingsUseCases
    plugins: PluginUseCases
    catalog: PluginCatalogRuntime
    plugin_agent: PluginAgentUseCasesPort
    capabilities: RunBoundCapabilities
    memory: MemoryRuntimes
    scoped_im: ScopedIMRuntimeSupervisor
    setup_im: IMOperationPort
    email: EmailOperationPort
    email_connections: EmailConnectionLifecyclePort
    profile: ContextRunSandboxProfileResolver
    environment: TaskEnvironmentRegistry
    context_runtime_cache: CacheArea
    protected_roots: Callable[[], tuple[Path, ...]]
    host_environment: HostExecutionSnapshot
    process_boundary: ResolvedProcessBoundary
    process_registry: ProcessRegistry
    process_home_registry: ProcessHomeRegistry
    zmq: IZmqHub
    upstream_proxy: TaskEgressUpstreamProxy | None
    session_network_route_resolver: RunSessionNetworkRouteResolver
    diagnostics: RuntimeDiagnosticSink
    capture: CompletionCaptureConfig
    clock: Callable[[], OccurredAt]
    deadline: Callable[[], LocalDeadline]
    storage_available: Callable[[], bool]
    spare_processes: SpareSandboxProcesses | None = None

    async def im_operations(self, context_id: ContextId) -> IMOperationPort:
        """The accounts one Context can use now, for a call without a Run."""

        return await self.scoped_im.effective_operations(
            setup_operations=self.setup_im, context_id=context_id, run_id=None
        )

    async def im_admission(self, context_id: ContextId) -> GatewaySessionAdmission:
        """The chats one Context's code can attach, from its own sessions."""

        return GatewaySessionAdmission(
            context_id=context_id,
            run_id=None,
            sessions=await self.scoped_im.effective_sessions(
                context_id=context_id, run_id=None
            ),
        )

    def operations(
        self,
        *,
        im: IMOperationPort,
        im_admission: RunIMAdmission,
        activation: RunActivation | None,
    ) -> NativeRunOwnedOperationBuilderFactory:
        """What builds the Host operations of a Run's calls, or of code's calls."""

        return NativeRunOwnedOperationBuilderFactory(
            live_permissions_factory=RunLivePermissionFactory(
                self.contexts,
                self.configurations,
                self.coordinator,
                self.authorities.filesystems,
            ),
            approval_grants=self.approval_grants,
            requester_targets=CurrentRequesterApprovalTargets(
                configurations=self.configurations,
                operations=im,
                secret_backend=self.secret_backend,
            ),
            context_messages=self.authorities.operations,
            activation=activation,
            contexts=self.contexts,
            access=self.authorities.access,
            commands=self.authorities.commands,
            coordinator=self.coordinator,
            configurations=self.configurations,
            clock=self.clock,
            deadline_factory=self.deadline,
            secret_backend=self.secret_backend,
            plugin_agent=self.plugin_agent,
            resources=self.authorities.resources,
            submission_files=self.authorities.submission_files,
            file_sources=self.authorities.file_sources,
            interaction_support=im,
            im_admission=im_admission,
            instance_state=lambda: self.catalog.state,
            settings=self.settings,
            public_base_url=self.bootstrap.public_base_url,
            endpoint_limit=self.bootstrap.runtime.webhook_endpoints_per_job,
            deliveries_per_minute=self.bootstrap.runtime.webhook_owned_deliveries_per_minute,
        )

    @asynccontextmanager
    async def __call__(
        self, *, activation: RunActivation, filesystem: ContextFilesystemProjection
    ) -> AsyncIterator[PythonRuntimeActor]:
        invocation = activation.run.invocation
        await self.configurations.plugin_configuration(
            invocation.context_id, invocation.run_id
        )
        await self.memory.binding(activation.run)
        sessions = await self.scoped_im.effective_sessions(
            context_id=invocation.context_id, run_id=invocation.run_id
        )
        im = await self.scoped_im.effective_operations(
            setup_operations=self.setup_im,
            context_id=invocation.context_id,
            run_id=invocation.run_id,
        )
        runtime_config = RunRuntimeConfigResolverFactory(
            self.configurations,
            self.secret_backend,
            lambda configuration: self.configurations.runtime_for(
                configuration
            ).registry,
        )
        run_operations = self.operations(
            im=im,
            im_admission=run_gateway_session_admission(activation, sessions),
            activation=activation,
        )

        def memory_resolver(*, activation: RunActivation) -> MemoryRuntimeResolver:
            return self.memory.resolver(activation.run)

        def package_resolver(*, activation: RunActivation) -> PackageMcpServerResolver:
            async def resolve() -> tuple[PackageMcpServer, ...]:
                await self.configurations.require_context_access(
                    activation.run.invocation.context_id
                )
                return self.capabilities.package_servers(run=activation.run)

            return resolve

        def streams(execution: CommittedStepExecution) -> bool:
            return model_streams_completion(
                self.inference().models,
                model_id=execution.run.driver.model_id
                or execution.settings.default_model_id,
                default_model_id=self.inference().default_model_id,
            )

        def require_activation(requested: RunActivation) -> None:
            if requested != activation:
                raise ValueError("Runtime transport belongs to another Run activation")

        def gateway_sessions(
            *, activation: RunActivation
        ) -> GatewaySessionLifecyclePort:
            require_activation(activation)
            return sessions

        def im_operations(*, activation: RunActivation) -> IMOperationPort:
            require_activation(activation)
            return im

        def readonly_roots(
            *, instance_root: Path, activation: RunActivation
        ) -> tuple[Path, ...]:
            require_activation(activation)
            if instance_root.resolve() != self.instance_root.resolve():
                raise ValueError("Runtime storage belongs to another Instance")
            return self.protected_roots()

        boundary = resolve_boundary_for_mode(self.process_boundary, activation.sandbox)
        context_id = invocation.context_id
        async with self.configurations.current_lineage(context_id) as lineage:
            leaf = lineage.nodes[-1]
            policy = CurrentFilePolicy(
                instance_id=activation.file_policy.instance_id,
                context_id=leaf.context_id,
                goal_epoch=leaf.permission_goal_epoch,
                lineage=lineage,
                agent_root=filesystem.shared_root,
                workspace_root=filesystem.workdir,
                personal_root=filesystem.user_root,
                home=Path.home(),
            )
            compiled = self.profile(
                activation=activation.model_copy(update={"file_policy": policy}),
                projection=filesystem,
                runtime_root=context_runtime_root(self.instance_root, context_id),
                environment_root=context_environment_root(
                    self.instance_root, context_id
                ),
                media_inputs_root=context_media_inputs_root(
                    self.instance_root, context_id
                ),
                constructor_private_tmp=boundary.kind is ProcessBoundaryKind.BWRAP
                and not boundary.isolation_released,
                isolation_released=boundary.isolation_released,
            )
            task_dotenv = capture_startup_task_dotenv(
                policy=policy,
                filesystem=filesystem,
                storage_profile=compiled.profile,
            )

        syscall = DirectVfsSyscallExecutorFactory(
            task_dotenv=task_dotenv,
            filesystem_views=self.authorities.filesystem_views,
            configurations=self.configurations,
            sandbox_profile_resolver=self.profile,
            runtime_config_resolver_factory=runtime_config,
            memory_runtime_resolver_factory=memory_resolver,
            readonly_root_resolver=readonly_roots,
            active_model_metadata_reader=self.active_model_metadata,
            run_owned_operation_builder_factory=run_operations,
            network_admission_factory=run_operations.network_admission,
            context_operations=self.authorities.operations,
            live_permissions_factory=run_operations.live_permissions_factory,
            gateway_sessions=gateway_sessions,
            email_connections=self.email_connections,
            email_operations=self.email,
            im_operations=im_operations,
            process_boundary=self.process_boundary,
            host_environment=self.host_environment,
            security_config=self.security,
            task_egress_upstream_proxy=self.upstream_proxy,
            package_mcp_server_resolver_factory=package_resolver,
            run_session_network_route_resolver=self.session_network_route_resolver,
        )
        launch = LiveSandboxLaunchConfigFactory(
            task_dotenv=task_dotenv,
            filesystem_views=self.authorities.filesystem_views,
            storage_available=self.storage_available,
            security_config=self.security,
            task_egress_upstream_proxy=self.upstream_proxy,
            zmq_hub=self.zmq,
            host_environment=self.host_environment,
            process_boundary=self.process_boundary,
            process_registry=self.process_registry,
            process_home_registry=self.process_home_registry,
            configurations=self.configurations,
            sandbox_profile_resolver=self.profile,
            tool_surface_resolver=ProductionRunToolSurfaceResolver(self.configurations),
            network_admission_factory=run_operations.network_admission,
            python_runtime_source=self.environment.require_python_runtime_source,
            session_network_route_resolver=self.session_network_route_resolver,
            spare_processes=self.spare_processes,
        )
        factory = ProductionPythonRuntimeFactoryBuilder(
            approval_grants=self.approval_grants,
            instance_root=self.instance_root,
            access=self.contexts,
            configurations=self.configurations,
            bootstrap=self.bootstrap,
            input_provider_factory=ContextStepInputProviderFactory(
                self.configurations,
                self.inference,
                self.secret_values,
                self.diagnostics,
                self.capture,
            ),
            syscall_executor_factory=syscall,
            sandbox_launch_config_factory=launch,
            environment_registry=self.environment,
            context_runtime_cache=self.context_runtime_cache,
            artifacts=RunPluginArtifactProvisioner(
                self.plugins, self.catalog, self.context_runtime_cache.require_available
            ),
            memory=self.memory,
            generation_observer=NamespaceGenerationObservation(
                self.diagnostics, self.clock
            ),
            mailbox_capacity=self.bootstrap.runtime.mailbox_queue_maxsize,
            clock=self.clock,
            decision_completion_is_streaming=streams,
        )()
        async with factory(activation=activation, filesystem=filesystem) as actor:
            yield actor
