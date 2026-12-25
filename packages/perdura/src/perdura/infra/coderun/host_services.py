"""What the resident code host of every Context uses from the Host."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.process_boundary import (
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import HostExecutionSnapshot
from perdura.abi.plugin.email import EmailConnectionLifecyclePort, EmailOperationPort
from perdura.abi.plugin.gateway import IMOperationPort
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_agent_use_cases import PluginAgentUseCasesPort
from perdura.app.prepared_communication_targets import CurrentRequesterApprovalTargets
from perdura.app.secret_operations import SecretOperationPort
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.coderun.execution_authorities import ContextExecutionAuthorities
from perdura.infra.plugin.run_bound_capabilities import (
    RunBoundCapabilities,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.context_live_permissions import (
    RunLivePermissionFactory,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.memory_runtimes import (
    MemoryRuntimes,
)
from perdura.infra.runtime.execution.network_routes import (
    SessionNetworkRouteResolver,
)
from perdura.infra.runtime.execution.run_communication_operations import (
    RunIMAdmission,
)
from perdura.infra.runtime.execution.run_gateway_session_admission import (
    GatewaySessionAdmission,
)
from perdura.infra.runtime.execution.run_owned_operation_factory import (
    NativeRunOwnedOperationBuilderFactory,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.infra.runtime.open_connections import OpenConnections
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.spare_sandbox import SpareSandboxProcesses
from perdura.infra.runtime.source_reconciliation import ReadPage
from perdura.infra.telemetry.otel import CompletionCaptureConfig
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.execution.profile_config import (
    SystemRuntimeConfig,
)
from perdura.primitive.identities import ContextId, OccurredAt


@dataclass(frozen=True)
class CodeHostServices:
    """The Host services a Context's code process, effects and calls are built from."""

    approval_grants: HostApprovalGrants
    connections: OpenConnections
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
    host_environment: HostExecutionSnapshot
    process_boundary: ResolvedProcessBoundary
    process_registry: ProcessRegistry
    process_home_registry: ProcessHomeRegistry
    upstream_proxy: TaskEgressUpstreamProxy | None
    session_network_route_resolver: SessionNetworkRouteResolver
    diagnostics: RuntimeDiagnosticSink
    capture: CompletionCaptureConfig
    clock: Callable[[], OccurredAt]
    deadline: Callable[[], LocalDeadline]
    storage_available: Callable[[], bool]
    page_reader: Callable[[TaskEgressAuthority], ReadPage]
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
    ) -> NativeRunOwnedOperationBuilderFactory:
        """What builds the Host operations of code's calls."""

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
                dashboard_base_url=self.bootstrap.public_base_url,
            ),
            context_messages=self.authorities.operations,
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
            submission_files=None,
            file_sources=self.authorities.file_sources,
            interaction_support=im,
            im_admission=im_admission,
            instance_state=lambda: self.catalog.state,
            settings=self.settings,
            public_base_url=self.bootstrap.public_base_url,
            endpoint_limit=self.bootstrap.runtime.webhook_endpoints_per_job,
            deliveries_per_minute=self.bootstrap.runtime.webhook_owned_deliveries_per_minute,
        )
