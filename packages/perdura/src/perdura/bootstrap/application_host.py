"""Single production composition root for resident application services."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    closing,
)
from dataclasses import dataclass
from functools import partial
from importlib.metadata import version
from pathlib import Path
from threading import get_ident
from time import monotonic, time
from uuid import uuid4

import httpx
from anyio import (
    CancelScope,
    Lock,
    create_task_group,
    current_time,
    from_thread,
    move_on_after,
    to_thread,
)
from loguru import logger
from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.process_environment import (
    HostExecutionSnapshot,
    capture_host_execution_snapshot,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.observability import RuntimeStartupPhaseName
from perdura.abi.plugin.email import EmailOperationPort
from perdura.abi.plugin.gateway import IMOperationPort
from perdura.abi.plugin.gateway_catalog import supports_restored_im_adapter
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import PluginCatalogPermissionObject
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderStop,
    bind_provider_stop,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    TracingCaptureRuntimeConfig,
)
from perdura.app.app_command_ports import AppCommandDispatcher, RunAppShellInvocation
from perdura.app.application_services import (
    ApplicationServices,
    SettingsCommandServices,
)
from perdura.app.backend_dashboard import BackendServerState
from perdura.app.channel_use_cases import ChannelUseCases
from perdura.app.code_run_queries import CodeRunQueries
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.config.service import ConfigService
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.app.context_activity_use_cases import ContextActivityUseCases
from perdura.app.context_actor_access import ContextActorAccess
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_builtin_upgrade import ContextBuiltinRepin
from perdura.app.context_capabilities import ContextCapabilitiesQuery
from perdura.app.context_deletion_use_cases import ContextDeletionUseCases
from perdura.app.context_exports import ContextExports
from perdura.app.context_lifecycle_use_cases import (
    ContextLifecycleUseCases,
    ReclaimedWorkspaceMessages,
)
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    ContextRuntimeView,
)
from perdura.app.context_settings_use_cases import ContextSettingsUseCases
from perdura.app.context_use_cases import ContextUseCases
from perdura.app.dashboard_search import DashboardSearchUseCases
from perdura.app.delivery_executor import (
    ContextDeliveryResourceReader,
    DurableDeliveryExecutor,
    restore_email_connections,
    retry_email_restores,
)
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.app.event_use_cases import EventUseCases
from perdura.app.file_use_cases import FileUseCases
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.inbound_workspace_delivery import InboundWorkspaces
from perdura.app.interaction_use_cases import (
    InteractionApplicationService,
    InteractionUseCases,
    SecretInteractionApplicationService,
    SecretInteractionUseCases,
)
from perdura.app.mcp_oauth_use_cases import (
    CompositeMcpOAuthServerResolver,
    McpOAuthApplicationService,
    OwnerlessMcpOAuthServerResolver,
    PackageMcpOAuthServerPort,
    PackageMcpOAuthServerResolver,
)
from perdura.app.memory_queries import MemoryApplicationService
from perdura.app.message_history import MessageHistoryUseCases
from perdura.app.open_model_requests import OpenModelRequests
from perdura.app.plugin.catalog import PluginLibraryRuntime
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_agent_use_cases import (
    PluginAgentUseCases,
    PluginAgentUseCasesPort,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.setup_config_binding import SetupPluginConfigs
from perdura.app.plugin_host.status import PluginStatus
from perdura.app.plugin_port_use_cases import PluginPortRuntime, PluginPortUseCases
from perdura.app.provider_configuration_service import ProviderConfigurationService
from perdura.app.runtime_availability import InstanceRootUnavailableError
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.app.settings_use_cases import SettingsUseCases, remember_always_allow
from perdura.app.setup_dashboard_service import SetupApplicationService
from perdura.app.update_use_cases import UpdateUseCases
from perdura.app.webhook_use_cases import WebhookUseCases
from perdura.app.work_item_use_cases import WorkItemUseCases
from perdura.bootstrap.code_run_downloads import CodeRunDownloads
from perdura.bootstrap.context_background_services import (
    compose_context_lifecycle_services,
    compose_context_observers,
)
from perdura.bootstrap.context_execution_composition import (
    compose_context_python_runtime,
    compose_context_scheduler,
)
from perdura.bootstrap.context_services import (
    ContextServices,
    compose_context_execution_services,
    compose_context_file_services,
    compose_context_owners,
    compose_context_reads,
    open_context_packages,
    workspace_folder_policy,
)
from perdura.bootstrap.context_transport_services import (
    compose_delivery_context_callbacks,
    compose_email_services,
    compose_im_services,
)
from perdura.bootstrap.host_runtime_services import (
    compose_host_configuration,
    prepare_host_plugin_registry,
    prepare_host_plugin_sources,
    prepare_host_process_services,
)
from perdura.bootstrap.instance_plugin_services import compose_instance_plugin_services
from perdura.bootstrap.settings_command import (
    open_settings_command,
    provider_app_config_registry,
)
from perdura.infra.coderun.code_residency import ContextCodeRuntimeFactory
from perdura.infra.coderun.execution_authorities import ContextExecutionAuthorities
from perdura.infra.config.bootstrap_reader import (
    project_runtime_host_config,
    resolve_final_bootstrap_config,
)
from perdura.infra.config.host_environment import (
    guarantee_host_uv,
    observe_host_environment,
)
from perdura.infra.config.paths import (
    PerduraPaths,
    build_instance_paths,
    instance_mcp_oauth_state_path,
    instance_secrets_operations_path,
)
from perdura.infra.config.sdk_environment import configure_host_sdk_environment
from perdura.infra.config.store import ConfigStore
from perdura.infra.config.task_egress_proxy import resolve_task_egress_proxy
from perdura.infra.diagnostics.bundle import write_inference_diagnostic_bundle
from perdura.infra.diagnostics.native_diagnostics_adapter import (
    LocalObservabilityReadAdapter,
)
from perdura.infra.diagnostics.observability_query import (
    InstanceReports,
    ObservabilityQueryProvider,
)
from perdura.infra.diagnostics.runtime_stats import read_process_memory
from perdura.infra.diagnostics.service import HealthService
from perdura.infra.diagnostics.store_usage import StoreUsageReader
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    context_app_data_dir,
)
from perdura.infra.persistence.fs.path_guard import resolve_confined_dashboard_asset
from perdura.infra.persistence.instance.generation_gate import InstanceStoreInspection
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_resources_root,
)
from perdura.infra.persistence.instance.store_readiness import (
    hold_validated_instance_store,
)
from perdura.infra.persistence.security.mcp_oauth_state import (
    JsonFileMcpOAuthStateStore,
)
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.declaration_store import (
    PLUGIN_DECLARATIONS_AREA,
    retained_declaration_keys,
)
from perdura.infra.plugin.external_catalog.github_marketplace_source import (
    GithubMarketplaceCatalogSource,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    EXTERNAL_CATALOG_AREA,
    MANIFEST_CACHE_KEY,
)
from perdura.infra.plugin.install import PluginContextFactory, load_plugins
from perdura.infra.plugin.manager import PluginPackage
from perdura.infra.plugin.mcp_oauth import InstalledPackageMcpOAuthAdapter
from perdura.infra.plugin.message_definition_package import (
    BuiltinPluginPackageIdentity,
    LoadedPluginMessageArtifacts,
    PinnedPluginMessageDefinitionPublicationLoader,
    ResourcePluginPackageReader,
    StoredPluginMessageDeclarationReader,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.package_root_store import (
    PLUGIN_PACKAGES_AREA,
    PluginPackageRootStore,
)
from perdura.infra.plugin.runtime_artifacts import instance_resource_state
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.open_file_limit import raise_open_file_limit
from perdura.infra.process.process_broker import ProcessBroker, ProcessBrokerLost
from perdura.infra.resource.dashboard_assets import DASHBOARD_ASSETS_DIR
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.builtin_plugin_packages import (
    builtin_plugin_package_identities,
    load_builtin_plugin_message_artifacts,
    open_builtin_plugin_package_snapshot,
    shipped_builtin_plugin_packages,
)
from perdura.infra.runtime.config.model_price import (
    read_configured_model_prices,
    read_model_price_off_loop,
)
from perdura.infra.runtime.config.runtime_queries import (
    LocalRuntimeQueryAdapter,
    build_local_backend_application_service,
)
from perdura.infra.runtime.context_activity_reads import LocalContextActivityReads
from perdura.infra.runtime.context_external_bootstrap import ExternalContextBootstrap
from perdura.infra.runtime.context_external_creation import LocalExternalContextCreation
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.context_initialization import (
    default_file_refusals,
    personal_context_intent,
)
from perdura.infra.runtime.context_memory_access import LocalContextMemoryAccess
from perdura.infra.runtime.context_observer_supervisor import (
    ContextObserverSupervisor,
    ObserverQuarantine,
)
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.app_shell_executor import AppShellExecutor
from perdura.infra.runtime.execution.context_shell_executor import (
    ContextShellExecutor,
)
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.execution.network_routes import (
    SessionNetworkRouteResolver,
    no_session_network_routes,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.execution.subscription_shell_launch import (
    SubscriptionShellLaunchFactory,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    shared_task_environment_cache,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.infra.runtime.gateway.im_operation_port import CoordinatedIMOperationPort
from perdura.infra.runtime.host_restart import HostRestart, HostRestartReason
from perdura.infra.runtime.instance_cache import CacheArea, InstanceCache
from perdura.infra.runtime.instance_lifecycle import (
    InstanceLifecycle,
    InstanceRuntimeCapabilities,
    _open_validated_instance_lifecycle,
)
from perdura.infra.runtime.instance_lock import InstanceLockHolder
from perdura.infra.runtime.instance_root_lease import InstanceRootLease
from perdura.infra.runtime.message_history import LocalMessageHistoryReads
from perdura.infra.runtime.permission_rule_migration import (
    migrate_stored_permission_rules,
)
from perdura.infra.runtime.process_scratch import ProcessScratch, open_process_scratch
from perdura.infra.runtime.provider_delivery import ProviderDeliveryResolverFactory
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.runtime_observer import LogAdvanceObservation
from perdura.infra.runtime.sandbox.network_egress import bind_host_configured_egress
from perdura.infra.runtime.sandbox.process_home import (
    ProcessHomeRegistry,
)
from perdura.infra.runtime.sandbox.spare_sandbox import SpareSandboxProcesses
from perdura.infra.runtime.sandbox.zmq_hub import ZMQHub
from perdura.infra.runtime.sandbox_mode import (
    host_sandbox_mode,
    record_host_sandbox_mode,
)
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.infra.runtime.shutdown_debt import (
    ShutdownDebtPublication,
    ShutdownDebtRecord,
)
from perdura.infra.runtime.stop_budget import (
    HOST_STOP_BROKER_CEILING_SECONDS,
    HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS,
    HOST_STOP_DEADLINE_SECONDS,
    HOST_STOP_ESCALATION_RESERVE_SECONDS,
    HOST_STOP_INTERPRETER_EXIT_CEILING_SECONDS,
    HOST_STOP_PROCESS_HOME_CEILING_SECONDS,
    HOST_STOP_ZMQ_CEILING_SECONDS,
)
from perdura.infra.runtime.tree_discard import TreeDiscard
from perdura.infra.runtime.unreferenced_secrets import delete_unreferenced_secrets_once
from perdura.infra.setup.playwright_runtime_probe import (
    PlaywrightProbeResult,
)
from perdura.infra.telemetry.capture import open_trace_capture
from perdura.infra.telemetry.otel import BindableLocalTraceCapture
from perdura.infra.telemetry.resource_sampler import (
    HostObservation,
    ResourceSampleFile,
    ResourceSampler,
    resolve_resource_file_path,
)
from perdura.infra.telemetry.runtime_diagnostics import (
    BindableRuntimeDiagnosticSink,
    RuntimeDiagnosticFileStore,
    RuntimeDiagnosticSink,
    resolve_runtime_diagnostic_file_path,
)
from perdura.infra.telemetry.span_file import SpanFileReader
from perdura.infra.telemetry.startup import (
    active as active_startup,
)
from perdura.infra.telemetry.startup import (
    startup_session,
)
from perdura.infra.telemetry.usage_file import UsageLedger, resolve_usage_file_path
from perdura.infra.transport.gateway.webhook.ingress import (
    ConfiguredWebhookIngressAuthenticator,
)
from perdura.infra.transport.gateway.webhook.models import WebhookIngressGuard
from perdura.infra.transport.remote_access.access import (
    dashboard_port_from_environment,
    dashboard_ui_url,
)
from perdura.infra.update_surface import RecentReleaseLookup, resolve_product_version
from perdura.kernel.actor.log_advance import CombinedLogAdvanceObserver, LogAdvanceHub
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.execution.profile_config import OTelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.models import ResourceScope
from perdura.primitive.identities import ContextId, InferenceAddress, OperationId
from perdura.primitive.object_identity import ObjectKind, new_object_id
from pydantic import BaseModel


class ShutdownClock:
    """One shared origin for ``shutdown_deadline``, marked at the first stop request.

    A shutdown releases what it holds or states what it kept. A resident HTTP host
    bounds its own connection drain (``http_server.py``'s
    ``timeout_graceful_shutdown``) before this module's teardown ever starts
    running -- the ASGI lifespan shutdown event that reaches
    :func:`_open_validated_application_services_with_process_broker`'s
    ``finally`` block fires only after that drain settles. Without a shared
    origin, that earlier phase and this module's teardown would each
    independently draw a fresh ``shutdown_deadline`` from whenever they
    happen to start, so a stop request that spends the whole declared
    deadline waiting for connections to drain would still hand the teardown
    below it a second full deadline -- doubling the declared bound instead of
    sharing it, the same bound the teardown below keeps across its steps.

    ``mark()`` records the wall-clock instant once; a later call is a no-op,
    so a second stop request cannot restart the budget (the same invariant
    the three-step teardown already keeps by only ever running once). It also
    sets this clock's provider stop, which wakes waits bound to this host.
    The signal is not a release policy and is not shared with another host.
    ``remaining()`` is what every clock reader actually consumes: the
    declared deadline minus whatever has already elapsed since the first
    mark, floored at zero. Until that mark, an ordinary Context close while
    the Host is still serving gets the declared deadline back unchanged and
    does not start the shared unwind phase. HTTP shutdown marks before the
    drain. A direct factory exit marks before Context scope exit. Either
    entry is the one start of this clock.
    """

    def __init__(self) -> None:
        self._marked_at: float | None = None
        self._unwind_started_at: float | None = None
        self._provider_stop = ProviderStop()
        self._restart: HostRestart | None = None

    def mark(self) -> None:
        self._provider_stop.set()
        if self._marked_at is None:
            self._marked_at = monotonic()

    def stop_to_restart(self, reason: HostRestartReason, detail: str) -> None:
        """Stop this Host so a new one takes over; the first reason is kept.

        It is the same stop as any other: the mark ends provider waits and
        refuses another Step dispatch at once, and whoever serves the Host
        ends it with the restart status once its ordinary shutdown is done.
        """

        if self._restart is None:
            self._restart = HostRestart(
                reason=reason, detail=detail, requested_at=time()
            )
            logger.log(
                "INFO"
                if reason is HostRestartReason.PLUGIN_DEPENDENCIES_INSTALLED
                else "ERROR",
                "[host] the Host stops to be started again; reason={} detail={}",
                reason.value,
                detail,
            )
        self.mark()

    def restart_on_broker_refusal(self, refusal: ProcessBrokerLost) -> None:
        """Stop to restart when work is refused for a broker nobody stopped.

        The process registry reports the first spawn its broker refused. A
        refusal while this Host is already stopping is that stop's own effect
        and asks for nothing; otherwise the broker cannot start the Host's
        work, whether or not it reported its own loss, and only a new Host
        brings one back.
        """

        if self._marked_at is not None:
            return
        self.stop_to_restart(HostRestartReason.PROCESS_BROKER_LOST, str(refusal))

    @property
    def restart(self) -> HostRestart | None:
        """Why this Host stopped to be started again, or None."""

        return self._restart

    @property
    def provider_stop(self) -> ProviderStop:
        """Signal set by ``mark`` for provider waits bound to this host."""

        return self._provider_stop

    def remaining(self, shutdown_deadline: float) -> float:
        if self._marked_at is None:
            return shutdown_deadline
        return max(0.0, shutdown_deadline - (monotonic() - self._marked_at))

    def unwind_allowance(self, shutdown_deadline: float) -> float:
        """Time left for Context and service release, keeping one escalation reserve.

        Before the first stop request this is ordinary cleanup. The caller's
        deadline is returned whole, and the shared phase does not start, so
        a running Host can close or roll back a Context without spending the
        stop that has not been requested.

        After ``mark``, the 65-second unwind ceiling is the whole phase,
        shared by every callback. A deadline no longer than the reserve is
        left intact so a short stop can still release what it holds.
        """

        if self._marked_at is None:
            return shutdown_deadline
        if self._unwind_started_at is None:
            self._unwind_started_at = monotonic()
        phase_left = max(
            0.0,
            HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS
            - (monotonic() - self._unwind_started_at),
        )
        remaining = self.remaining(shutdown_deadline)
        reserve = (
            0.0
            if remaining <= HOST_STOP_ESCALATION_RESERVE_SECONDS
            else HOST_STOP_ESCALATION_RESERVE_SECONDS
        )
        return min(phase_left, max(0.0, remaining - reserve))


@dataclass(frozen=True)
class OpenedHttpApplication:
    services: ApplicationServices
    webhook_authenticator: ConfiguredWebhookIngressAuthenticator
    public_base_url: str
    root_lease: InstanceRootLease
    runtime_diagnostic_sink: RuntimeDiagnosticSink


def _remaining_seconds(deadline_at: float) -> float:
    """Seconds left before ``deadline_at``, floored at zero.

    Never negative: a step whose predecessor already exhausted the shared
    budget still runs, bounded to effectively no time, rather than being
    handed a negative timeout.
    """

    return max(0.0, deadline_at - current_time())


class DefaultApplicationServicesFactory:
    """Open the sole resident runtime used by local CLI and HTTP composition."""

    def __init__(
        self,
        *,
        dashboard_port: int | None = None,
        package_mcp_oauth_port: PackageMcpOAuthServerPort | None = None,
        plugin_package_roots: PluginPackageRootStore | None = None,
        app_shell_invocation: RunAppShellInvocation | None = None,
        task_session_network_route_resolver: SessionNetworkRouteResolver = (
            no_session_network_routes
        ),
    ) -> None:
        self._dashboard_port = (
            dashboard_port_from_environment()
            if dashboard_port is None
            else dashboard_port
        )
        self._package_mcp_oauth_port = package_mcp_oauth_port
        self._plugin_package_roots = plugin_package_roots
        self._app_shell_invocation = app_shell_invocation
        self._task_session_network_route_resolver = task_session_network_route_resolver

    def open(
        self,
        *,
        config: BaseModel | None,
        store_root: Path,
        backend_server_state: BackendServerState,
        shutdown_deadline: float | None = None,
        shutdown_clock: ShutdownClock | None = None,
    ) -> AbstractAsyncContextManager[ApplicationServices]:
        if shutdown_deadline is None:
            shutdown_deadline = HOST_STOP_DEADLINE_SECONDS
        return _open_application_services(
            dashboard_port=self._dashboard_port,
            config=config,
            store_root=store_root,
            shutdown_deadline=shutdown_deadline,
            shutdown_clock=shutdown_clock,
            backend_server_state=backend_server_state,
            package_mcp_oauth_port=self._package_mcp_oauth_port,
            plugin_package_roots=self._plugin_package_roots,
            app_shell_invocation=self._app_shell_invocation,
            task_session_network_route_resolver=self._task_session_network_route_resolver,
        )

    def open_http(
        self,
        *,
        config: BaseModel | None,
        store_root: Path,
        shutdown_deadline: float,
        shutdown_clock: ShutdownClock | None = None,
        backend_server_state: BackendServerState,
    ) -> AbstractAsyncContextManager[OpenedHttpApplication]:
        return _open_composed_application(
            dashboard_port=self._dashboard_port,
            config=config,
            store_root=store_root,
            shutdown_deadline=shutdown_deadline,
            shutdown_clock=shutdown_clock,
            backend_server_state=backend_server_state,
            package_mcp_oauth_port=self._package_mcp_oauth_port,
            plugin_package_roots=self._plugin_package_roots,
            app_shell_invocation=self._app_shell_invocation,
            task_session_network_route_resolver=self._task_session_network_route_resolver,
        )

    def open_settings_command(
        self,
        *,
        config: BaseModel | None,
        store_root: Path,
    ) -> AbstractAsyncContextManager[SettingsCommandServices]:
        return open_settings_command(
            config=config,
            store_root=store_root,
        )


async def _run_builtin_plugin_loader(
    loader: Callable[[], tuple[PluginStatus, ...]],
) -> tuple[PluginStatus, ...]:
    return await to_thread.run_sync(loader, abandon_on_cancel=False)


@asynccontextmanager
async def _open_application_services(
    *,
    dashboard_port: int,
    config: BaseModel | None,
    store_root: Path,
    shutdown_deadline: float,
    shutdown_clock: ShutdownClock | None = None,
    backend_server_state: BackendServerState,
    package_mcp_oauth_port: PackageMcpOAuthServerPort | None,
    plugin_package_roots: PluginPackageRootStore | None,
    app_shell_invocation: RunAppShellInvocation | None,
    task_session_network_route_resolver: SessionNetworkRouteResolver,
) -> AsyncIterator[ApplicationServices]:
    async with _open_composed_application(
        dashboard_port=dashboard_port,
        config=config,
        store_root=store_root,
        shutdown_deadline=shutdown_deadline,
        shutdown_clock=shutdown_clock,
        backend_server_state=backend_server_state,
        package_mcp_oauth_port=package_mcp_oauth_port,
        plugin_package_roots=plugin_package_roots,
        app_shell_invocation=app_shell_invocation,
        task_session_network_route_resolver=task_session_network_route_resolver,
    ) as opened:
        active_startup().emit_host_spans()
        yield opened.services


@asynccontextmanager
async def _open_composed_application(
    *,
    dashboard_port: int,
    config: BaseModel | None,
    store_root: Path,
    shutdown_deadline: float,
    shutdown_clock: ShutdownClock | None = None,
    backend_server_state: BackendServerState,
    package_mcp_oauth_port: PackageMcpOAuthServerPort | None,
    plugin_package_roots: PluginPackageRootStore | None,
    app_shell_invocation: RunAppShellInvocation | None,
    task_session_network_route_resolver: SessionNetworkRouteResolver,
) -> AsyncIterator[OpenedHttpApplication]:
    if shutdown_deadline <= 0:
        raise ValueError(
            "application_host.py:_open_application_services: shutdown deadline "
            f"must be positive; shutdown_deadline={shutdown_deadline!r}"
        )
    with startup_session():
        # The CLI resolves the log level and instance path before composition, so
        # this is not the first read; it is the one place that records the whole
        # inherited surface where a later boundary's behaviour can be traced to it.
        with active_startup().phase(RuntimeStartupPhaseName.CONFIG_LOAD):
            configure_host_sdk_environment()
            open_files = raise_open_file_limit()
            logger.debug(
                "[host-environment] open_file_limit before={before} after={after} hard={hard}",
                before=open_files.before,
                after=open_files.after,
                hard=open_files.hard,
            )
            host_environment = guarantee_host_uv(
                capture_host_execution_snapshot(os.environ)
            )
            observation = observe_host_environment(os.environ)
            logger.debug(
                "[host-environment] declared={declared!r} undeclared_perdura={undeclared!r} "
                "outbound_tls_trust={trust!r}",
                declared=tuple(
                    f"{variable.name}:{variable.boundary.value}"
                    for variable in observation.declared_present
                ),
                undeclared=observation.undeclared_perdura_names,
                trust=tuple(
                    f"{override.name}={override.path}"
                    for override in observation.outbound_tls_overrides
                ),
            )
            paths = build_instance_paths(repo_root=Path.cwd(), instance_dir=store_root)
            bootstrap = resolve_final_bootstrap_config(
                config,
                paths=paths,
                providers=provider_app_config_registry(),
            )
            otel, security = project_runtime_host_config(bootstrap)
            task_egress_proxy = resolve_task_egress_proxy(
                security.task_egress_proxy,
                host_environment,
            )
            logger.debug(
                "[task-egress-proxy] source={} endpoint={}",
                task_egress_proxy.source,
                task_egress_proxy.diagnostic_endpoint or "none",
            )
        store_open = active_startup().start(RuntimeStartupPhaseName.STORE_OPEN)
        holder = InstanceLockHolder(
            pid=os.getpid(),
            started_at=time(),
            runtime_id=f"application-{uuid4().hex}",
            listen_origin=f"http://127.0.0.1:{dashboard_port}",
            product_version=resolve_product_version(),
        )
        try:
            async with hold_validated_instance_store(
                instance_root=paths.instance_dir,
                holder=holder,
            ) as inspection:
                store_open.stop()
                async with _open_validated_application_services(
                    runtime_id=holder.runtime_id,
                    dashboard_url=dashboard_ui_url("127.0.0.1", dashboard_port),
                    paths=paths,
                    bootstrap=bootstrap,
                    otel=otel,
                    security=security,
                    task_egress_upstream_proxy=task_egress_proxy.proxy,
                    host_environment=host_environment,
                    inspection=inspection,
                    shutdown_deadline=shutdown_deadline,
                    shutdown_clock=shutdown_clock,
                    backend_server_state=backend_server_state,
                    package_mcp_oauth_port=package_mcp_oauth_port,
                    plugin_package_roots=plugin_package_roots,
                    app_shell_invocation=app_shell_invocation,
                    task_session_network_route_resolver=task_session_network_route_resolver,
                ) as application:
                    yield application
        finally:
            store_open.stop()


@asynccontextmanager
async def _open_validated_application_services(
    *,
    runtime_id: str,
    dashboard_url: str,
    paths: PerduraPaths,
    bootstrap: FinalBootstrapConfig,
    otel: OTelConfig,
    security: SecurityConfig,
    task_egress_upstream_proxy: TaskEgressUpstreamProxy | None,
    host_environment: HostExecutionSnapshot,
    inspection: InstanceStoreInspection,
    shutdown_deadline: float,
    shutdown_clock: ShutdownClock | None = None,
    backend_server_state: BackendServerState,
    package_mcp_oauth_port: PackageMcpOAuthServerPort | None,
    plugin_package_roots: PluginPackageRootStore | None,
    app_shell_invocation: RunAppShellInvocation | None,
    task_session_network_route_resolver: SessionNetworkRouteResolver,
) -> AsyncIterator[OpenedHttpApplication]:
    builtin_sources = await to_thread.run_sync(shipped_builtin_plugin_packages)
    effective_shutdown_clock = (
        shutdown_clock if shutdown_clock is not None else ShutdownClock()
    )

    def instance_root_lost(failure: InstanceRootUnavailableError) -> None:
        effective_shutdown_clock.stop_to_restart(
            HostRestartReason.INSTANCE_ROOT_LOST, str(failure)
        )

    def process_broker_lost(failure: ProcessBrokerLost) -> None:
        effective_shutdown_clock.stop_to_restart(
            HostRestartReason.PROCESS_BROKER_LOST, str(failure)
        )

    def control_plane_faulted(error: BaseException) -> None:
        effective_shutdown_clock.stop_to_restart(
            HostRestartReason.CONTROL_PLANE_FAULTED,
            f"{type(error).__name__}: {error}",
        )

    with (
        InstanceRootLease(paths.instance_dir, on_lost=instance_root_lost) as root_lease,
        InstanceCache.open(
            instance_cache_root(paths.instance_dir),
            root_lease=root_lease,
            keep={
                PLUGIN_DECLARATIONS_AREA: retained_declaration_keys(
                    instance_cache_root(paths.instance_dir)
                ),
                PLUGIN_PACKAGES_AREA: (
                    str(package.content_digest) for package in builtin_sources
                ),
                EXTERNAL_CATALOG_AREA: (MANIFEST_CACHE_KEY,),
            },
        ) as instance_cache,
        ExitStack() as holds,
    ):
        package_roots = (
            PluginPackageRootStore.for_user(instance_cache)
            if plugin_package_roots is None
            else plugin_package_roots
        )
        process_scratch = holds.enter_context(open_process_scratch(instance_cache))
        async with ProcessBroker.running(on_lost=process_broker_lost) as process_broker:
            process_registry = ProcessRegistry(
                process_broker,
                on_refused=effective_shutdown_clock.restart_on_broker_refusal,
            )
            try:
                chromium, process_boundary = await prepare_host_plugin_sources(
                    package_roots=package_roots,
                    builtin_sources=builtin_sources,
                    process_registry=process_registry,
                    process_scratch=process_scratch,
                )
                # A Host without the OS sandbox still starts; `perdura status`
                # reports this record while this Host holds the Instance.
                await to_thread.run_sync(
                    record_host_sandbox_mode,
                    paths.instance_dir,
                    host_sandbox_mode(process_boundary, runtime_id=runtime_id),
                )
                builtin_plugin_packages = holds.enter_context(
                    open_builtin_plugin_package_snapshot(package_roots, builtin_sources)
                )
                # The same signal mark() sets. Lifespan and request work inherit
                # it here, including a factory exit that never enters uvicorn.
                with bind_provider_stop(effective_shutdown_clock.provider_stop):
                    async with _open_validated_application_services_with_process_broker(
                        runtime_id=runtime_id,
                        root_lease=root_lease,
                        on_control_plane_fault=control_plane_faulted,
                        dashboard_url=dashboard_url,
                        paths=paths,
                        bootstrap=bootstrap,
                        otel=otel,
                        security=security,
                        task_egress_upstream_proxy=task_egress_upstream_proxy,
                        host_environment=host_environment,
                        inspection=inspection,
                        shutdown_deadline=shutdown_deadline,
                        shutdown_clock=effective_shutdown_clock,
                        backend_server_state=backend_server_state,
                        package_mcp_oauth_port=package_mcp_oauth_port,
                        app_shell_invocation=app_shell_invocation,
                        task_session_network_route_resolver=task_session_network_route_resolver,
                        builtin_plugin_packages=builtin_plugin_packages,
                        package_roots=package_roots,
                        process_scratch=process_scratch,
                        tree_discard=TreeDiscard(
                            instance_cache, instance_root=paths.instance_dir
                        ),
                        context_runtime_cache=instance_cache.area(
                            CONTEXT_RUNTIME_CACHE_AREA
                        ),
                        external_catalog_cache=instance_cache.area(
                            EXTERNAL_CATALOG_AREA
                        ),
                        process_registry=process_registry,
                        process_broker=process_broker,
                        chromium=chromium,
                        process_boundary=process_boundary,
                    ) as application:
                        yield application
            finally:
                effective_shutdown_clock.mark()
                with CancelScope(shield=True):
                    await process_broker.aclose(
                        timeout=effective_shutdown_clock.remaining(shutdown_deadline)
                    )


@asynccontextmanager
async def _open_validated_application_services_with_process_broker(
    *,
    runtime_id: str,
    root_lease: InstanceRootLease,
    on_control_plane_fault: Callable[[BaseException], None],
    dashboard_url: str,
    paths: PerduraPaths,
    bootstrap: FinalBootstrapConfig,
    otel: OTelConfig,
    security: SecurityConfig,
    task_egress_upstream_proxy: TaskEgressUpstreamProxy | None,
    host_environment: HostExecutionSnapshot,
    inspection: InstanceStoreInspection,
    shutdown_deadline: float,
    shutdown_clock: ShutdownClock | None = None,
    backend_server_state: BackendServerState,
    package_mcp_oauth_port: PackageMcpOAuthServerPort | None,
    app_shell_invocation: RunAppShellInvocation | None,
    task_session_network_route_resolver: SessionNetworkRouteResolver,
    builtin_plugin_packages: tuple[PluginPackage, ...],
    package_roots: PluginPackageRootStore,
    process_scratch: ProcessScratch,
    tree_discard: TreeDiscard,
    context_runtime_cache: CacheArea,
    external_catalog_cache: CacheArea,
    process_registry: ProcessRegistry,
    chromium: PlaywrightProbeResult,
    process_boundary: ResolvedProcessBoundary,
    process_broker: ProcessBroker,
) -> AsyncIterator[OpenedHttpApplication]:
    app_commands = AppCommandDispatcher(app_shell_invocation)
    host_egress = bind_host_configured_egress(task_egress_upstream_proxy)
    storage = ConfigStore(paths)
    (
        plugin_registry,
        package_archive,
        github_marketplace_source,
    ) = prepare_host_plugin_registry(
        bootstrap=bootstrap,
        chromium=chromium,
        package_roots=package_roots,
        process_scratch=process_scratch,
        external_catalog_cache=external_catalog_cache,
        storage_guard=context_runtime_cache.require_available,
    )
    instance_state_provider, secret_backend, config_service = (
        compose_host_configuration(
            paths=paths,
            bootstrap=bootstrap,
            plugin_registry=plugin_registry,
            storage=storage,
        )
    )
    (
        effective_security,
        driver_registry,
        process_home_registry,
        task_environment_registry,
        shell_runtime,
    ) = await prepare_host_process_services(
        security=security,
        process_boundary=process_boundary,
        bootstrap=bootstrap,
        paths=paths,
        host_environment=host_environment,
        process_registry=process_registry,
        tree_discard=tree_discard,
        context_runtime_cache=context_runtime_cache,
        process_scratch=process_scratch,
        shutdown_deadline=shutdown_deadline,
    )
    plugin_context_factory = PluginContextFactory(
        plugin_registry=plugin_registry,
        driver_registry=driver_registry,
        secret_service=config_service,
        shell_runtime=shell_runtime,
        egress=host_egress,
    )
    plugin_loader = partial(
        load_plugins,
        plugin_registry=plugin_registry,
        driver_registry=driver_registry,
        secret_service=config_service,
        package_loader=lambda: builtin_plugin_packages,
        shell_runtime=shell_runtime,
        egress=host_egress,
    )
    with active_startup().phase(RuntimeStartupPhaseName.PROVIDER_INIT):
        await _run_builtin_plugin_loader(plugin_loader)
    builtin_package_identities = builtin_plugin_package_identities(
        builtin_plugin_packages
    )
    plugin_asset_grants = SignedPluginAssetGrantAuthority.create()
    zmq_hub = ZMQHub(
        high_water_mark=effective_security.sandbox_zmq_hwm,
        silence_timeout=effective_security.sandbox_silence_timeout,
    )
    await zmq_hub.ensure_started()
    spare_processes = SpareSandboxProcesses(
        registry=process_registry,
        capacity=effective_security.sandbox_spare_processes,
    )
    instance_publication_loader = PinnedPluginMessageDefinitionPublicationLoader(
        ResourcePluginPackageReader(
            state_selector=instance_resource_state,
            store=ContentAddressedResourceStore(
                instance_resources_root(paths.instance_dir)
            ),
            scope=ResourceScope.INSTANCE,
        ),
        builtin_package_identities,
        declarations=StoredPluginMessageDeclarationReader(package_roots),
    )
    runtime_diagnostic_sink = BindableRuntimeDiagnosticSink()
    trace_capture_binding = BindableLocalTraceCapture()
    runtime_diagnostic_resources = ExitStack()
    activity = LogAdvanceHub(location="Host activity")
    store_recover = active_startup().start(RuntimeStartupPhaseName.STORE_RECOVER)
    release_lock = Lock()
    resources_released = False

    async def release_resources() -> None:
        nonlocal resources_released
        async with release_lock:
            if resources_released:
                return
            resources_released = True
            await _close_host_runtime_services(
                root_lease=root_lease,
                shutdown_deadline=shutdown_deadline,
                shutdown_clock=shutdown_clock,
                zmq_hub=zmq_hub,
                spare_processes=spare_processes,
                process_registry=process_registry,
                process_broker=process_broker,
                process_home_registry=process_home_registry,
                paths=paths,
                runtime_diagnostic_resources=runtime_diagnostic_resources,
                activity=activity,
                release_only=True,
            )

    async def release_on_root_loss() -> None:
        await root_lease.invalidated.wait()
        await root_lease.released.wait()
        with CancelScope(shield=True):
            try:
                await release_resources()
            except Exception:
                logger.exception("[instance_root] Host resource release failed")

    @asynccontextmanager
    async def mark_stop_on_exit() -> AsyncIterator[None]:
        """Mark the shared clock at this open's exit, before scope unwind.

        Entered inside the instance lifecycle, so its exit runs before that
        lifecycle leaves and before Context residency unwinds. HTTP shutdown
        has already marked; this call then does nothing. A direct factory
        exit has not, and marking only later in resource teardown would let
        Context unwind spend a full deadline and then start another one.
        """

        try:
            yield
        finally:
            if shutdown_clock is not None:
                shutdown_clock.mark()

    try:
        async with (
            _open_validated_instance_lifecycle(
                root_lease=root_lease,
                on_control_plane_fault=on_control_plane_fault,
                instance_root=paths.instance_dir,
                inspection=inspection,
                instance_publication_loader=instance_publication_loader,
                observer=CombinedLogAdvanceObserver(LogAdvanceObservation(), activity),
                mailbox_capacity=bootstrap.runtime.mailbox_queue_maxsize,
                runtime_operation_timeout_seconds=bootstrap.runtime.execution.runtime_operation_timeout_seconds,
                sandbox=bootstrap.runtime.security.sandbox,
                approval=bootstrap.runtime.security.approval,
                network=bootstrap.runtime.security.network,
                host_environment=host_environment,
                capability_factory=lambda runtime: _open_instance_runtime_capabilities(
                    app_commands=app_commands,
                    dashboard_url=dashboard_url,
                    activity=activity,
                    runtime=runtime,
                    registry=plugin_registry,
                    config=config_service,
                    bootstrap=bootstrap,
                    secret_backend=secret_backend,
                    asset_grants=plugin_asset_grants,
                    plugin_context_factory=plugin_context_factory,
                    driver_registry=driver_registry,
                    package_archive=package_archive,
                    process_registry=process_registry,
                    runtime_diagnostic_sink=runtime_diagnostic_sink,
                    github_marketplace_source=github_marketplace_source,
                    host_egress=host_egress,
                    task_environment_registry=task_environment_registry,
                    host_environment=host_environment,
                    process_boundary=process_boundary,
                    process_home_registry=process_home_registry,
                    zmq_hub=zmq_hub,
                    spare_processes=spare_processes,
                    upstream_proxy=task_egress_upstream_proxy,
                    task_session_network_route_resolver=task_session_network_route_resolver,
                    completion_capture=trace_capture_binding,
                    security=effective_security,
                    builtin_package_identities=builtin_package_identities,
                    builtin_context_artifacts=load_builtin_plugin_message_artifacts(
                        builtin_plugin_packages, scope=MessageScope.CONTEXT
                    ),
                    shutdown_deadline=shutdown_deadline,
                    shutdown_clock=shutdown_clock,
                    package_roots=package_roots,
                    tree_discard=tree_discard,
                    process_scratch=process_scratch,
                    context_runtime_cache=context_runtime_cache,
                ),
            ) as opened,
            mark_stop_on_exit(),
        ):
            store_recover.stop()
            lifecycle = opened.lifecycle
            instance_state_provider.bind(lifecycle)
            tracing_config = TracingCaptureRuntimeConfig(
                trace_enabled=lifecycle.state.settings.trace_enabled,
                retention_max_diagnostics=lifecycle.state.settings.retention_max_diagnostics,
                evaluation_preset=lifecycle.state.settings.evaluation_preset,
            )
            runtime_diagnostic_store = runtime_diagnostic_resources.enter_context(
                closing(
                    RuntimeDiagnosticFileStore(
                        resolve_runtime_diagnostic_file_path(paths.instance_dir),
                        storage_guard=root_lease.require,
                        retention_max_records=tracing_config.retention_max_diagnostics
                        * 20,
                        host_runtime_id=runtime_id,
                    )
                )
            )
            runtime_diagnostic_sink.bind(
                runtime_diagnostic_store, latest=runtime_diagnostic_store
            )
            observation = _build_host_observation(
                instance_root=paths.instance_dir,
                lifecycle=lifecycle,
                contexts=opened.capabilities.context_runtime.contexts,
                registry=plugin_registry,
                max_records=tracing_config.retention_max_diagnostics * 20,
                storage_guard=root_lease.require,
            )
            async with open_trace_capture(
                otel=otel,
                tracing=tracing_config,
                instance_dir=paths.instance_dir,
                capture_binding=trace_capture_binding,
            ) as span_reader:
                services = await _build_application_services(
                    host_runtime_id=runtime_id,
                    lifecycle=lifecycle,
                    bootstrap=bootstrap,
                    config=config_service,
                    plugin_registry=plugin_registry,
                    storage=storage,
                    secret_backend=secret_backend,
                    asset_grants=plugin_asset_grants,
                    backend_server_state=backend_server_state,
                    span_reader=span_reader,
                    runtime_diagnostic_store=runtime_diagnostic_store,
                    process_boundary=process_boundary,
                    mcp_oauth_state_path=instance_mcp_oauth_state_path(
                        paths.instance_dir
                    ),
                    package_mcp_oauth_port=package_mcp_oauth_port,
                    package_archive=package_archive,
                    context_port_runtime=_ContextPluginPortRuntime(
                        lifecycle, opened.capabilities.context_configurations
                    ),
                    capabilities=opened.capabilities,
                    app_commands=app_commands,
                    observation=observation,
                )
                async with create_task_group() as root_tasks:
                    root_tasks.start_soon(release_on_root_loss)
                    root_tasks.start_soon(observation.run)
                    try:
                        yield OpenedHttpApplication(
                            services=services,
                            webhook_authenticator=ConfiguredWebhookIngressAuthenticator(
                                config=config_service,
                                guard=WebhookIngressGuard(),
                                runtime=services.runtime,
                                secret_backend=secret_backend,
                                context_configurations=opened.capabilities.context_configurations,
                                im_accounts=opened.capabilities.scoped_im_runtime,
                            ),
                            public_base_url=bootstrap.public_base_url,
                            root_lease=root_lease,
                            runtime_diagnostic_sink=runtime_diagnostic_sink,
                        )
                    finally:
                        root_tasks.cancel_scope.cancel()
    finally:
        store_recover.stop()
        try:
            with CancelScope(shield=True):
                await release_resources()
        finally:
            runtime_diagnostic_resources.close()
            remaining = (
                shutdown_deadline
                if shutdown_clock is None
                else shutdown_clock.remaining(shutdown_deadline)
            )
            with move_on_after(
                min(HOST_STOP_INTERPRETER_EXIT_CEILING_SECONDS, remaining),
                shield=True,
            ):
                await activity.aclose()


async def _close_host_runtime_services(
    *,
    root_lease: InstanceRootLease | None = None,
    shutdown_deadline: float,
    shutdown_clock: ShutdownClock | None,
    zmq_hub: ZMQHub,
    spare_processes: SpareSandboxProcesses,
    process_registry: ProcessRegistry,
    process_broker: ProcessBroker,
    process_home_registry: ProcessHomeRegistry,
    paths: PerduraPaths,
    runtime_diagnostic_resources: ExitStack,
    activity: LogAdvanceHub,
    release_only: bool = False,
) -> None:
    if shutdown_clock is not None:
        shutdown_clock.mark()
    starting_budget = (
        shutdown_deadline
        if shutdown_clock is None
        else shutdown_clock.remaining(shutdown_deadline)
    )
    deadline_at = current_time() + starting_budget
    # A spare holds no Task and is not a debt of this stop: it is ended before
    # the release evidence is taken, so a clean stop records and writes nothing.
    with move_on_after(
        min(HOST_STOP_ESCALATION_RESERVE_SECONDS, _remaining_seconds(deadline_at)),
        shield=True,
    ):
        await spare_processes.aclose()
    try:
        try:
            publication = ShutdownDebtPublication(
                paths.instance_dir, root_lease=root_lease
            )
            before_release = ShutdownDebtRecord(
                processes=process_broker.snapshot_release_identities(),
                hub_sockets=zmq_hub.unreleased_sockets(),
                entries=process_home_registry.unreleased_namespaces(),
            )
            # Written ahead of the bounded release on this thread: it spends
            # none of the stop budget, and a process that exits during the
            # release still leaves it for the next start to reclaim.
            published = publication.publish(before_release)
            if not published:
                logger.warning(
                    "[application_host] shutdown resource evidence publication unconfirmed"
                )
        finally:
            try:
                with move_on_after(
                    min(
                        HOST_STOP_ZMQ_CEILING_SECONDS,
                        _remaining_seconds(deadline_at),
                    ),
                    shield=True,
                ):
                    await zmq_hub.stop()
            finally:
                try:
                    process_grace = min(
                        HOST_STOP_ESCALATION_RESERVE_SECONDS,
                        _remaining_seconds(deadline_at),
                    )
                    with move_on_after(process_grace, shield=True):
                        await process_registry.shutdown_all(grace_s=process_grace)
                finally:
                    try:
                        # Broker close escalates even when its waiting budget is exhausted.
                        with CancelScope(shield=True):
                            await process_broker.aclose(
                                timeout=min(
                                    HOST_STOP_BROKER_CEILING_SECONDS,
                                    _remaining_seconds(deadline_at),
                                )
                            )
                    finally:
                        with move_on_after(
                            min(
                                HOST_STOP_PROCESS_HOME_CEILING_SECONDS,
                                _remaining_seconds(deadline_at),
                            ),
                            shield=True,
                        ):
                            await process_home_registry.aclose()
        report = ShutdownDebtRecord(
            processes=process_broker.unreleased_identities(),
            hub_sockets=zmq_hub.unreleased_sockets(),
            entries=process_home_registry.unreleased_namespaces(),
        )
        # Confirmed release clears the statement; what stayed is restated.
        if not publication.publish(report):
            logger.warning(
                "[application_host] final shutdown resource evidence publication unconfirmed"
            )
        if not report.is_clean:
            logger.warning("[application_host] shutdown retained resources: {}", report)
    finally:
        try:
            if not release_only:
                runtime_diagnostic_resources.close()
        finally:
            if not release_only:
                with move_on_after(
                    min(
                        HOST_STOP_INTERPRETER_EXIT_CEILING_SECONDS,
                        _remaining_seconds(deadline_at),
                    ),
                    shield=True,
                ):
                    await activity.aclose()


@dataclass(frozen=True)
class _LiveInstanceRuntimeCapabilities(InstanceRuntimeCapabilities):
    execution_authorities: ContextExecutionAuthorities
    plugin_agent: PluginAgentUseCasesPort
    memory: MemoryApplicationService
    email_operations: EmailOperationPort
    im_operations: IMOperationPort
    contexts: ContextUseCases
    context_configurations: ContextRuntimeQueries
    context_actors: ContextActorAccess
    context_admission: ContextAdmissionCoordinator
    context_files: FileUseCases
    context_events: EventUseCases
    context_settings: ContextSettingsUseCases
    context_plugins: ContextPluginUseCases
    context_lifecycle: ContextLifecycleUseCases
    context_deletion: ContextDeletionUseCases
    context_exports: ContextExports
    code_runs: CodeRunQueries
    search: DashboardSearchUseCases
    context_channels: ChannelUseCases
    context_interactions: InteractionApplicationService
    context_secret_interactions: SecretInteractionApplicationService
    plugin_library_runtime: PluginLibraryRuntime
    context_runtime: ContextHostRuntime
    scoped_im_runtime: ScopedIMRuntimeSupervisor
    context_observers: ContextObserverSupervisor


@dataclass(frozen=True)
class _ProviderRetryHint:
    """A retried model request changes its Context's progress without a commit.

    The hint is published on the Host loop, whichever thread recorded it.
    """

    contexts: ContextSupervisor
    token: from_thread.EventLoopToken
    loop_thread: int

    def __call__(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        if (
            diagnostic.code is not RuntimeDiagnosticCode.INFERENCE_RETRY
            or diagnostic.context_id is None
        ):
            return
        if get_ident() == self.loop_thread:
            self.contexts.publish_live_hint(diagnostic.context_id)
            return
        from_thread.run_sync(
            self.contexts.publish_live_hint, diagnostic.context_id, token=self.token
        )


@asynccontextmanager
async def _open_context_services(
    *,
    app_commands: AppCommandDispatcher,
    dashboard_url: str,
    runtime_diagnostic_sink: BindableRuntimeDiagnosticSink,
    runtime: InstanceLifecycle,
    activity: LogAdvanceHub,
    registry: PluginRegistry,
    driver_registry: RuntimeDriverRegistry,
    config: ConfigService,
    bootstrap: FinalBootstrapConfig,
    plugins: PluginUseCases,
    setup_plugin_configs: SetupPluginConfigs,
    settings: SettingsUseCases,
    secret_backend: SecretOperationBackend,
    plugin_context_factory: PluginContextFactory,
    builtin_package_identities: frozenset[BuiltinPluginPackageIdentity],
    builtin_context_artifacts: LoadedPluginMessageArtifacts,
    shutdown_deadline: float,
    shutdown_clock: ShutdownClock | None = None,
    sandbox_profile: ContextRunSandboxProfileResolver,
    package_roots: PluginPackageRootStore,
    approval_grants: HostApprovalGrants,
) -> AsyncIterator[ContextServices]:
    async with AsyncExitStack() as resources:
        context_packages = await open_context_packages(
            resources=resources,
            registry=registry,
            plugin_context_factory=plugin_context_factory,
            bootstrap=bootstrap,
            shutdown_deadline=shutdown_deadline,
            shutdown_clock=shutdown_clock,
            plugins=plugins,
            runtime=runtime,
            package_roots=package_roots,
            secret_backend=secret_backend,
            resident_state=lambda context_id: contexts.resident_state(context_id),
        )
        open_requests = OpenModelRequests()
        (
            contexts,
            context_admission,
            context_configurations,
            context_transports,
            context_commands,
        ) = await compose_context_owners(
            open_requests=open_requests,
            app_commands=app_commands,
            diagnostics=runtime_diagnostic_sink,
            package_roots=package_roots,
            runtime=runtime,
            config=config,
            builtin_package_identities=builtin_package_identities,
            builtin_context_artifacts=builtin_context_artifacts,
            bootstrap=bootstrap,
            plugins=plugins,
            activity=activity,
            shutdown_deadline=shutdown_deadline,
            shutdown_clock=shutdown_clock,
            context_packages=context_packages,
            registry=registry,
            driver_registry=driver_registry,
        )
        memory_runtimes = await resources.enter_async_context(
            MemoryRuntimes(
                materializer=context_packages,
                access=LocalContextMemoryAccess(
                    directories=contexts.directories,
                    contexts=contexts,
                    instance_state=lambda: runtime.state,
                    configurations=context_configurations,
                    coordinator=context_admission,
                ),
                secret_backend=secret_backend,
                directories=contexts.directories,
                cleanup_timeout_seconds=shutdown_deadline,
                stop_clock=shutdown_clock,
            )
        )
        context_reads, context_memory, context_code_runs, context_results = (
            compose_context_reads(
                registry=registry,
                memory_runtimes=memory_runtimes,
                runtime=runtime,
                contexts=contexts,
                context_configurations=context_configurations,
                config=config,
            )
        )
        context_deadline = partial(
            create_local_deadline,
            bootstrap.runtime.execution.runtime_operation_timeout_seconds,
        )
        (
            context_access,
            library,
            export_reads,
            context_exports,
            context_files,
            context_channels,
            context_search,
        ) = compose_context_file_services(
            runtime=runtime,
            contexts=contexts,
            context_reads=context_reads,
            context_configurations=context_configurations,
            context_admission=context_admission,
            context_commands=context_commands,
            config=config,
            context_deadline=context_deadline,
            plugins=plugins,
            context_transports=context_transports,
            bootstrap=bootstrap,
        )
        observer_quarantine = ObserverQuarantine()
        provisioner, context_service, context_plugins, execution_authorities = (
            compose_context_execution_services(
                conversations=library.conversations,
                observer_quarantine=observer_quarantine,
                context_configurations=context_configurations,
                runtime=runtime,
                contexts=contexts,
                context_admission=context_admission,
                context_reads=context_reads,
                context_results=context_results,
                context_access=context_access,
                config=config,
                context_commands=context_commands,
                context_deadline=context_deadline,
                plugins=plugins,
                settings=settings,
                secret_backend=secret_backend,
                setup_plugin_configs=setup_plugin_configs,
                export_reads=export_reads,
                registry=registry,
                memory_runtimes=memory_runtimes,
                sandbox_profile=sandbox_profile,
                bootstrap=bootstrap,
                dashboard_url=dashboard_url,
                approval_grants=approval_grants,
                # The invalidation the person's settings writes call.
                backend_changed=context_channels.invalidate_backend,
                inference_diagnostic=runtime_diagnostic_sink.latest_inference_record,
                native_inference_diagnostic=runtime_diagnostic_sink.latest_native_inference_record,
            )
        )
        runtime_diagnostic_sink.listen(
            _ProviderRetryHint(contexts, from_thread.current_token(), get_ident())
        )
        async with contexts.running():
            # Before any owner opens, so no Context composes an obsolete pin.
            repin_started = monotonic()
            await ContextBuiltinRepin(
                runtime=contexts,
                catalog=runtime,
                registry=registry,
                diagnostics=runtime_diagnostic_sink,
                clock=runtime.command_time,
            ).repin_all()
            logger.debug(
                "[startup] Context Builtin rebinding took {:.3f} s",
                monotonic() - repin_started,
            )
            intent = personal_context_intent(
                state=runtime.state,
                context_id=ContextId(new_object_id(ObjectKind.AGENT)),
                operation_id=OperationId(new_object_id(ObjectKind.OPERATION)),
                builtin_packages=builtin_package_identities,
                file_refusals=default_file_refusals(host_home=Path.home()),
            )
            await provisioner.create(intent)
            security = runtime.host_security()
            migration_started = monotonic()
            await migrate_stored_permission_rules(
                contexts=contexts,
                instance=runtime,
                home=Path.home(),
                instance_private_root=security.instance_private_root,
                timeout_seconds=(
                    bootstrap.runtime.execution.runtime_operation_timeout_seconds
                ),
            )
            logger.debug(
                "[startup] Context permission migration took {:.3f} s",
                monotonic() - migration_started,
            )
            yield ContextServices(
                open_requests=open_requests,
                service=context_service,
                configurations=context_configurations,
                actors=contexts,
                admission=context_admission,
                files=context_files,
                runtime=library,
                channels=context_channels,
                interactions=InteractionUseCases(
                    context_access,
                    approval_grants=approval_grants,
                    reopen_reclaimed=ReclaimedWorkspaceMessages(context_access),
                    remember_always=lambda entries, seed: remember_always_allow(
                        runtime, entries, seed=seed
                    ),
                ),
                secret_interactions=SecretInteractionUseCases(context_access, settings),
                events=EventUseCases(
                    context_access, public_base_url=bootstrap.public_base_url
                ),
                settings=ContextSettingsUseCases(
                    context_access, config, settings=settings
                ),
                plugins=context_plugins,
                search=context_search,
                memory=context_memory,
                code_runs=context_code_runs,
                memory_runtimes=memory_runtimes,
                lifecycle=ContextLifecycleUseCases(
                    context_access,
                    wait_timeout_seconds=bootstrap.runtime.execution.runtime_operation_timeout_seconds,
                ),
                exports=context_exports,
                execution_authorities=execution_authorities,
                observer_quarantine=observer_quarantine,
            )


@asynccontextmanager
async def _open_instance_runtime_capabilities(
    *,
    app_commands: AppCommandDispatcher,
    dashboard_url: str,
    runtime: InstanceLifecycle,
    activity: LogAdvanceHub,
    registry: PluginRegistry,
    config: ConfigService,
    bootstrap: FinalBootstrapConfig,
    secret_backend: SecretOperationBackend,
    asset_grants: SignedPluginAssetGrantAuthority,
    plugin_context_factory: PluginContextFactory,
    driver_registry: RuntimeDriverRegistry,
    package_archive: CanonicalPluginArchiveAdapter,
    process_registry: ProcessRegistry,
    runtime_diagnostic_sink: BindableRuntimeDiagnosticSink,
    github_marketplace_source: GithubMarketplaceCatalogSource,
    host_egress: HostConfiguredEgressFactory,
    task_environment_registry: TaskEnvironmentRegistry,
    host_environment: HostExecutionSnapshot,
    process_boundary: ResolvedProcessBoundary,
    process_home_registry: ProcessHomeRegistry,
    zmq_hub: ZMQHub,
    spare_processes: SpareSandboxProcesses,
    upstream_proxy: TaskEgressUpstreamProxy | None,
    task_session_network_route_resolver: SessionNetworkRouteResolver,
    completion_capture: BindableLocalTraceCapture,
    security: SecurityConfig,
    builtin_package_identities: frozenset[BuiltinPluginPackageIdentity],
    builtin_context_artifacts: LoadedPluginMessageArtifacts,
    shutdown_deadline: float,
    shutdown_clock: ShutdownClock | None = None,
    package_roots: PluginPackageRootStore,
    process_scratch: ProcessScratch,
    tree_discard: TreeDiscard,
    context_runtime_cache: CacheArea,
) -> AsyncIterator[_LiveInstanceRuntimeCapabilities]:
    approval_grants = HostApprovalGrants()
    (
        settings,
        setup_plugin_configs,
        setup,
        plugin_runtime_lifecycle,
        plugins,
        dependency_installation,
        sandbox_profile,
    ) = await compose_instance_plugin_services(
        secret_backend=secret_backend,
        config=config,
        runtime=runtime,
        registry=registry,
        bootstrap=bootstrap,
        package_roots=package_roots,
        plugin_context_factory=plugin_context_factory,
        package_archive=package_archive,
        asset_grants=asset_grants,
        process_registry=process_registry,
        github_marketplace_source=github_marketplace_source,
        host_environment=host_environment,
        security=security,
        task_environment_registry=task_environment_registry,
        context_configurations=lambda: context.configurations,
        restart_host=partial(
            (
                ShutdownClock() if shutdown_clock is None else shutdown_clock
            ).stop_to_restart,
            HostRestartReason.PLUGIN_DEPENDENCIES_INSTALLED,
        ),
    )
    async with (
        _open_context_services(
            app_commands=app_commands,
            dashboard_url=dashboard_url,
            approval_grants=approval_grants,
            runtime_diagnostic_sink=runtime_diagnostic_sink,
            activity=activity,
            settings=settings,
            secret_backend=secret_backend,
            plugins=plugins,
            setup_plugin_configs=setup_plugin_configs,
            runtime=runtime,
            registry=registry,
            driver_registry=driver_registry,
            config=config,
            bootstrap=bootstrap,
            plugin_context_factory=plugin_context_factory,
            builtin_package_identities=builtin_package_identities,
            builtin_context_artifacts=builtin_context_artifacts,
            shutdown_deadline=shutdown_deadline,
            shutdown_clock=shutdown_clock,
            sandbox_profile=sandbox_profile,
            package_roots=package_roots,
        ) as context,
    ):
        plugin_agent = PluginAgentUseCases(
            plugins,
            context.runtime,
            catalog=PluginCatalogPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, catalog_identity="plugins"
            ),
            contexts=context.actors,
            configurations=context.configurations,
            deadline_factory=partial(
                create_local_deadline,
                bootstrap.runtime.execution.runtime_operation_timeout_seconds,
            ),
        )
        email_configuration, email = compose_email_services(
            registry=registry,
            package_roots=package_roots,
            context_configurations=context.configurations,
            secret_backend=secret_backend,
            bootstrap=bootstrap,
            host_egress=host_egress,
            plugin_library_runtime=context.runtime,
            email_certificates=context.execution_authorities.email_certificates,
            admission=context.admission,
            settings=settings,
        )
        inbound_workspaces = InboundWorkspaces(
            coordinator=context.admission,
            contexts=context.actors,
            commands=context.runtime.commands,
            lineage_for_held=context.configurations.lineage_for_held,
            directory=lambda: runtime.state.contexts,
            clock=runtime.command_time,
            deadline=context.runtime.new_deadline,
        )
        im_runtime, scoped_im_runtime, enrich_committed_im_event = compose_im_services(
            approval_grants=approval_grants,
            inbound_workspaces=inbound_workspaces,
            registry=registry,
            runtime=runtime,
            secret_backend=secret_backend,
            bootstrap=bootstrap,
            plugin_library_runtime=context.runtime,
            context_configurations=context.configurations,
            context_actors=context.actors,
            setup=setup,
            package_roots=package_roots,
            host_egress=host_egress,
        )
        delivery_secrets, prepare_email_lease = compose_delivery_context_callbacks(
            context_configurations=context.configurations,
            secret_backend=secret_backend,
            context_actors=context.actors,
            email=email,
            runtime=runtime,
            residencies=lambda: residencies,
        )
        try:
            async with im_runtime:
                for profile in runtime.state.gateways.profiles:
                    if (
                        profile.owner.scope is OwnerScopeKind.INSTANCE
                        and (not profile.retired)
                        and supports_restored_im_adapter(registry, profile.platform)
                    ):
                        await im_runtime.restore(profile)
                coordinated_im_operations = CoordinatedIMOperationPort(
                    setup=setup, transport=im_runtime, gateway_specs=registry
                )
                providers = ProviderDeliveryResolverFactory(
                    im=scoped_im_runtime,
                    email=email,
                    gateway_specs=registry.list_gateway_specs(),
                ).build()
                delivery = DurableDeliveryExecutor(
                    runtime=context.runtime,
                    providers=providers,
                    resources=ContextDeliveryResourceReader(context.runtime),
                    delivery_policies=context.runtime.transports,
                    prepare_delivery=context.runtime.transports.prepare,
                    secret_resolvers=delivery_secrets,
                )
                (
                    python_runtime,
                    execution_clock,
                    execution_deadline,
                ) = compose_context_python_runtime(
                    approval_grants=approval_grants,
                    bootstrap=bootstrap,
                    runtime=runtime,
                    plugins=plugins,
                    context_configurations=context.configurations,
                    secret_backend=secret_backend,
                    config=config,
                    context_actors=context.actors,
                    memory_runtimes=context.memory_runtimes,
                    context_admission=context.admission,
                    execution_authorities=context.execution_authorities,
                    security=security,
                    settings=settings,
                    plugin_agent=plugin_agent,
                    scoped_im_runtime=scoped_im_runtime,
                    coordinated_im_operations=coordinated_im_operations,
                    email=email,
                    sandbox_profile=sandbox_profile,
                    task_environment_registry=task_environment_registry,
                    context_runtime_cache=context_runtime_cache,
                    host_environment=host_environment,
                    process_boundary=process_boundary,
                    process_registry=process_registry,
                    process_home_registry=process_home_registry,
                    zmq_hub=zmq_hub,
                    spare_processes=spare_processes,
                    upstream_proxy=upstream_proxy,
                    task_session_network_route_resolver=task_session_network_route_resolver,
                    runtime_diagnostic_sink=runtime_diagnostic_sink,
                    completion_capture=completion_capture,
                )
                schedule = DurableScheduleExecutor(
                    runtime=context.runtime,
                    deliveries=delivery,
                    diagnostic_sink=runtime_diagnostic_sink,
                    clock=SystemScheduleClock().now,
                    idle_maintenance=context.runtime.conversations.reconcile_idle_maintenance,
                )
                execution = compose_context_scheduler(
                    context_actors=context.actors,
                    admission=context.runtime.conversations,
                    open_requests=context.open_requests,
                    context_configurations=context.configurations,
                    python_runtime=python_runtime,
                    execution_authorities=context.execution_authorities,
                    context_admission=context.admission,
                    execution_deadline=execution_deadline,
                    config=config,
                    execution_clock=execution_clock,
                    bootstrap=bootstrap,
                    runtime_diagnostic_sink=runtime_diagnostic_sink,
                    directory=lambda: runtime.state.contexts,
                    code_runtime_factory=ContextCodeRuntimeFactory(
                        python_runtime,
                        context.runtime.conversations,
                        ContextCapabilitiesQuery(
                            python_runtime.configurations,
                            dashboard_url=dashboard_url,
                        ),
                        context.execution_authorities.creation,
                        CodeRunDownloads(bootstrap),
                    ),
                )
                context_shell = ContextShellExecutor(
                    runtime=context.runtime,
                    coordinator=context.admission,
                    configurations=context.configurations,
                    filesystems=context.execution_authorities.filesystems,
                    launch=SubscriptionShellLaunchFactory(
                        instance_root=config.instance_dir,
                        profiles=sandbox_profile,
                        process_boundary=process_boundary,
                        context_runtime_cache=context_runtime_cache,
                    ),
                    secret_backend=secret_backend,
                    approval_grants=approval_grants,
                    host_environment=host_environment,
                    host_execution=security.host_execution,
                    upstream_proxy=upstream_proxy,
                )
                app_shell = AppShellExecutor(
                    runtime=context.runtime,
                    coordinator=context.admission,
                    configurations=context.configurations,
                    shell=context_shell,
                    instance_root=config.instance_dir,
                )
                app_commands.bind_default_runner(app_shell)
                context_observers = compose_context_observers(
                    context_actors=context.actors,
                    execution_authorities=context.execution_authorities,
                    context_configurations=context.configurations,
                    plugin_library_runtime=context.runtime,
                    schedule=schedule,
                    delivery=delivery,
                    ingress=CommunicationIngressService(
                        context.runtime,
                        workspaces=inbound_workspaces,
                        approval_grants=approval_grants,
                    ),
                    runtime_diagnostic_sink=runtime_diagnostic_sink,
                    shutdown_deadline=shutdown_deadline,
                    shutdown_clock=shutdown_clock,
                    observer_quarantine=context.observer_quarantine,
                    owns_live_operation=app_shell.owns_operation,
                )
                run_closing, residencies, context_deletion, webhook_deliveries = (
                    compose_context_lifecycle_services(
                        approval_grants=approval_grants,
                        registry=registry,
                        context_actors=context.actors,
                        runtime=runtime,
                        execution_authorities=context.execution_authorities,
                        context_admission=context.admission,
                        execution=execution,
                        execution_deadline=execution_deadline,
                        execution_clock=execution_clock,
                        package_roots=package_roots,
                        context_configurations=context.configurations,
                        memory_runtimes=context.memory_runtimes,
                        scoped_im_runtime=scoped_im_runtime,
                        context_observers=context_observers,
                        shutdown_deadline=shutdown_deadline,
                        shutdown_clock=shutdown_clock,
                        activity=activity,
                        runtime_diagnostic_sink=runtime_diagnostic_sink,
                        config=config,
                        plugin_library_runtime=context.runtime,
                        enrich_committed_im_event=enrich_committed_im_event,
                        inbound_workspaces=inbound_workspaces,
                        task_environment_registry=task_environment_registry,
                    )
                )
                email_restore = partial(
                    retry_email_restores,
                    runtime=runtime,
                    email=email,
                    configuration=email_configuration,
                    contexts=context.actors,
                    connections=EmailConnectionUseCases(runtime),
                    prepare_lease=prepare_email_lease,
                    source_failures=context.runtime,
                )
                unrestored_email = await restore_email_connections(
                    runtime=runtime,
                    email=email,
                    configuration=email_configuration,
                    contexts=context.actors,
                    connections=EmailConnectionUseCases(runtime),
                    prepare_lease=prepare_email_lease,
                    source_failures=context.runtime,
                )
                async with (
                    execution,
                    context_observers,
                    scoped_im_runtime,
                    create_task_group() as context_tasks,
                ):
                    await context_deletion.resume()
                    await run_closing.repair_closed_ancestors(
                        context.actors.read_startup_lifecycle
                    )
                    context_tasks.start_soon(residencies.run)
                    context_tasks.start_soon(
                        partial(
                            delete_unreferenced_secrets_once,
                            secret_backend,
                            instance=runtime,
                            contexts=context.actors,
                            retired_receipts=instance_secrets_operations_path(
                                config.instance_dir
                            ),
                        )
                    )
                    context_tasks.start_soon(webhook_deliveries.run)
                    context_tasks.start_soon(tree_discard.run)
                    context_tasks.start_soon(dependency_installation.run)
                    if unrestored_email:
                        context_tasks.start_soon(email_restore, unrestored_email)
                    try:
                        yield _LiveInstanceRuntimeCapabilities(
                            execution_authorities=context.execution_authorities,
                            contexts=context.service,
                            context_configurations=context.configurations,
                            context_actors=context.actors,
                            context_admission=context.admission,
                            context_settings=context.settings,
                            context_plugins=context.plugins,
                            context_lifecycle=context.lifecycle,
                            context_deletion=context_deletion,
                            context_exports=context.exports,
                            search=context.search,
                            memory=context.memory,
                            code_runs=context.code_runs,
                            context_events=context.events,
                            context_files=context.files,
                            context_channels=context.channels,
                            context_interactions=context.interactions,
                            context_secret_interactions=context.secret_interactions,
                            plugin_library_runtime=context.runtime,
                            context_runtime=context.runtime,
                            setup=setup,
                            settings=settings,
                            plugin_agent=plugin_agent,
                            plugins=plugins,
                            plugin_runtime_lifecycle=plugin_runtime_lifecycle,
                            email_operations=email,
                            im_operations=coordinated_im_operations,
                            scoped_im_runtime=scoped_im_runtime,
                            context_observers=context_observers,
                        )
                    finally:
                        context_tasks.cancel_scope.cancel()
        finally:
            await email.aclose()


@dataclass(frozen=True)
class _ContextPluginPortRuntime:
    instance: InstanceLifecycle
    configurations: ContextRuntimeQueries

    @property
    def state(self):
        return self.instance.state

    async def plugin_configuration(
        self, context_id: ContextId, inference_id: InferenceAddress | None
    ) -> ResolvedContext:
        return await self.configurations.plugin_configuration(context_id, inference_id)

    async def require_context_access(self, context_id: ContextId) -> None:
        await self.configurations.require_context_access(context_id)

    def runtime_for(self, configuration: ResolvedContext) -> ContextRuntimeView:
        return self.configurations.runtime_for(configuration)


def _build_host_observation(
    *,
    instance_root: Path,
    lifecycle: InstanceLifecycle,
    contexts: ContextSupervisor,
    registry: PluginRegistry,
    max_records: int,
    storage_guard: Callable[[], object],
) -> HostObservation:
    samples_path = resolve_resource_file_path(instance_root)
    return HostObservation(
        ledger=UsageLedger(
            resolve_usage_file_path(instance_root),
            max_buckets=max_records,
            started_at=time(),
        ),
        sampler=ResourceSampler(
            instance_root=instance_root,
            contexts=contexts,
            directory=lambda: lifecycle.state.contexts,
            process_rss=read_process_memory,
            clock=time,
        ),
        samples=ResourceSampleFile(samples_path, max_samples=max_records),
        samples_path=samples_path,
        storage_guard=storage_guard,
        contexts=contexts,
        directory=lambda: lifecycle.state.contexts,
        prices=lambda: read_configured_model_prices(
            lifecycle.state.settings, registry.resolve_provider_capability
        ),
    )


async def _build_application_services(
    *,
    host_runtime_id: str,
    app_commands: AppCommandDispatcher,
    lifecycle: InstanceLifecycle,
    bootstrap: FinalBootstrapConfig,
    config: ConfigService,
    plugin_registry: PluginRegistry,
    storage: ConfigStore,
    secret_backend: SecretOperationBackend,
    asset_grants: SignedPluginAssetGrantAuthority,
    backend_server_state: BackendServerState,
    span_reader: SpanFileReader | None,
    runtime_diagnostic_store: RuntimeDiagnosticFileStore,
    process_boundary: ResolvedProcessBoundary,
    mcp_oauth_state_path: Path,
    package_archive: CanonicalPluginArchiveAdapter,
    context_port_runtime: PluginPortRuntime,
    package_mcp_oauth_port: PackageMcpOAuthServerPort | None = None,
    capabilities: _LiveInstanceRuntimeCapabilities,
    observation: HostObservation,
) -> ApplicationServices:
    runtime_queries = LocalRuntimeQueryAdapter(
        config=config,
        runtime=lifecycle,
        settings=capabilities.settings,
        process_boundary=process_boundary,
    )
    observability_reads = LocalObservabilityReadAdapter(
        runtime=capabilities.context_runtime,
        settings=capabilities.settings,
        process_boundary=process_boundary,
        span_reader=span_reader,
        runtime_diagnostic_store=runtime_diagnostic_store,
        store_usage=StoreUsageReader(
            instance_root=config.instance_dir,
            directory=lambda: lifecycle.state.contexts,
            shared_task_environment_root=shared_task_environment_cache(
                config.instance_dir
            ).root,
        ),
        startup=active_startup(),
        resolve_capability=plugin_registry.resolve_provider_capability,
        host_runtime_id=host_runtime_id,
        context_opened_at=capabilities.context_observers.opened_at,
    )
    observability_query_provider = ObservabilityQueryProvider(observability_reads)
    instance_reports = InstanceReports(
        usage=lambda context_id: observability_reads.usage(
            context_id=context_id, inference_id=None
        ),
        directory=lambda: lifecycle.state.contexts,
        buckets=observation.usage_buckets,
        samples=observation.resource_samples,
    )
    mcp_oauth = McpOAuthApplicationService(
        state_store=JsonFileMcpOAuthStateStore(mcp_oauth_state_path, clock=time),
        resolver=CompositeMcpOAuthServerResolver(
            ownerless=OwnerlessMcpOAuthServerResolver(capabilities.plugins),
            package=PackageMcpOAuthServerResolver(
                package_mcp_oauth_port
                if package_mcp_oauth_port is not None
                else InstalledPackageMcpOAuthAdapter(
                    plugins=capabilities.plugins,
                    package_archive=package_archive,
                    registry=plugin_registry,
                )
            ),
        ),
        secrets=capabilities.settings,
        client_factory=httpx.AsyncClient,
    )
    context_creation = LocalExternalContextCreation(
        secrets=secret_backend,
        folders=workspace_folder_policy(config.instance_dir),
        directory=lambda: lifecycle.state.contexts,
        contexts=capabilities.context_runtime.contexts,
        reads=capabilities.execution_authorities.reads,
        commands=capabilities.execution_authorities.commands,
        coordinator=capabilities.context_admission,
        configurations=capabilities.context_configurations,
        provisioning=capabilities.execution_authorities.provisioning,
        bootstrap=ExternalContextBootstrap(
            runtime=capabilities.execution_authorities.operator,
            queries=capabilities.context_configurations,
            contexts=capabilities.context_runtime.contexts,
            plugins=capabilities.plugins,
            context_plugins=capabilities.context_plugins,
            files=capabilities.context_files,
        ),
        instance_root=config.instance_dir,
        clock=lifecycle.command_time,
        deadline=lifecycle.new_deadline,
    )
    await context_creation.reconcile()

    async def write_inference_archive(
        context_id: ContextId, inference_id: InferenceAddress, output: Path
    ) -> None:
        await to_thread.run_sync(
            write_inference_diagnostic_bundle,
            config.instance_dir,
            context_id,
            inference_id,
            output,
        )

    services = ApplicationServices(
        activity=ContextActivityUseCases(
            ContextActivityQueries(
                LocalContextActivityReads(
                    contexts=capabilities.context_runtime.contexts,
                    coordinator=capabilities.context_admission,
                    reads=LocalOperatorContextReads(
                        instance=lifecycle,
                        contexts=capabilities.context_runtime.contexts,
                        configurations=capabilities.context_configurations,
                        bindings=plugin_registry,
                    ),
                )
            )
        ),
        context_creation=context_creation,
        work_items=WorkItemUseCases(
            runtime=capabilities.execution_authorities.operator,
            reopen_reclaimed=ReclaimedWorkspaceMessages(
                capabilities.execution_authorities.operator
            ),
        ),
        history=MessageHistoryUseCases(
            LocalMessageHistoryReads(
                instance=lifecycle, contexts=capabilities.context_runtime.contexts
            )
        ),
        diagnostics=DiagnosticsQueries(
            observability_query_provider,
            instance_reports=instance_reports,
            write_inference_archive=write_inference_archive,
        ),
        contexts=capabilities.contexts,
        context_settings=capabilities.context_settings,
        context_plugins=capabilities.context_plugins,
        context_lifecycle=capabilities.context_lifecycle,
        context_deletion=capabilities.context_deletion,
        context_exports=capabilities.context_exports,
        code_runs=capabilities.code_runs,
        search=capabilities.search,
        plugin_library_runtime=capabilities.plugin_library_runtime,
        runtime=capabilities.context_runtime,
        setup=SetupApplicationService(capabilities.setup),
        health=HealthService(
            plugin_registry=plugin_registry,
            storage=storage,
            setup_service=capabilities.setup,
            dashboard_assets_dir=DASHBOARD_ASSETS_DIR,
            runtime_state=lambda: lifecycle.state,
            runtime_fault=lambda: lifecycle.control_plane_fault,
            process_boundary=process_boundary,
        ),
        runtime_queries=runtime_queries,
        channels=capabilities.context_channels,
        interactions=capabilities.context_interactions,
        secret_interactions=capabilities.context_secret_interactions,
        files=capabilities.context_files,
        events=capabilities.context_events,
        memory=capabilities.memory,
        updates=UpdateUseCases(
            summary_provider=RecentReleaseLookup(),
            version_provider=lambda: version("perdura"),
        ),
        webhooks=WebhookUseCases(),
        plugin_ports=PluginPortUseCases(
            plugin_registry,
            asset_grants,
            context_port_runtime,
            resolve_confined_dashboard_asset,
            partial(context_app_data_dir, config.instance_dir),
            app_commands=app_commands,
        ),
        plugins=capabilities.plugins,
        settings=capabilities.settings,
        backend=build_local_backend_application_service(
            config=config,
            runtime=lifecycle,
            settings=capabilities.settings,
            server_state=backend_server_state,
            process_boundary=process_boundary,
        ),
        provider_configuration=ProviderConfigurationService(
            registry=plugin_registry,
            settings=capabilities.settings,
            runtime=lifecycle,
            read_price=lambda provider, model_name: read_model_price_off_loop(
                provider,
                model_name,
                resolve_capability=plugin_registry.resolve_provider_capability,
            ),
        ),
        mcp_oauth=mcp_oauth,
    )
    return services


__all__ = ["DefaultApplicationServicesFactory"]
