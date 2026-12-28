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
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.process_environment import (
    HostExecutionSnapshot,
    capture_host_execution_snapshot,
)
from perdura.abi.observability import RuntimeStartupPhaseName
from perdura.abi.plugin.gateway_catalog import supports_restored_im_adapter
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN, OwnerScopeKind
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
from perdura.app.always_allow_settings import AlwaysAllowSettings
from perdura.app.app_command_ports import AppCommandDispatcher, RunAppShellInvocation
from perdura.app.application_services import (
    ApplicationServices,
    SettingsCommandServices,
)
from perdura.app.backend_dashboard import BackendServerState
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.context_activity_use_cases import ContextActivityUseCases
from perdura.app.context_actor_access import ready_context_entry
from perdura.app.context_builtin_upgrade import ContextBuiltinRepin
from perdura.app.context_completion import ContextCompletionUseCases
from perdura.app.context_deletion_use_cases import ContextDeletionUseCases
from perdura.app.context_lifecycle_use_cases import (
    ReclaimedWorkspaceMessages,
)
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    ContextRuntimeView,
)
from perdura.app.context_secret_writes import (
    ContextSecretWriter,
    PersonalContextSecrets,
)
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.app.email_connection_restore import (
    restore_email_connections,
    retry_email_restores,
)
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.gateway_session_use_cases import end_runtimes_of_an_earlier_host
from perdura.app.mcp_oauth_use_cases import (
    CompositeMcpOAuthServerResolver,
    HostMcpSignIn,
    McpOAuthApplicationService,
    OwnerlessMcpOAuthServerResolver,
    PackageMcpOAuthServerPort,
    PackageMcpOAuthServerResolver,
)
from perdura.app.message_history import MessageHistoryUseCases
from perdura.app.plugin_agent_use_cases import (
    PluginAgentUseCases,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackage
from perdura.app.plugin_port_use_cases import PluginPortUseCases
from perdura.app.provider_configuration_service import ProviderConfigurationService
from perdura.app.provider_request import ContextDeliveryResourceReader
from perdura.app.runtime_availability import InstanceRootUnavailableError
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.app.secret_reads import secrets_at_hand
from perdura.app.setup_dashboard_service import SetupApplicationService
from perdura.app.update_use_cases import UpdateUseCases
from perdura.app.webhook_use_cases import WebhookUseCases
from perdura.app.work_item_use_cases import WorkItemUseCases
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
    compose_context_owners,
    compose_context_packages,
    compose_context_services,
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
from perdura.bootstrap.host_services import HostServices
from perdura.bootstrap.instance_plugin_services import (
    InstancePluginServices,
    compose_instance_plugin_services,
)
from perdura.bootstrap.settings_command import (
    open_settings_command,
)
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
    instance_secrets_dir,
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
    instance_upgrade_snapshot_root,
)
from perdura.infra.persistence.instance.store_readiness import (
    hold_validated_instance_store,
)
from perdura.infra.persistence.security.mcp_oauth_state import (
    JsonFileMcpOAuthStateStore,
)
from perdura.infra.persistence.security.secrets.factory import stored_secret_values
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.declaration_store import (
    PLUGIN_DECLARATIONS_AREA,
    retained_declaration_keys,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    EXTERNAL_CATALOG_AREA,
    MANIFEST_CACHE_KEY,
)
from perdura.infra.plugin.install import PluginContextFactory
from perdura.infra.plugin.manager import load_plugins
from perdura.infra.plugin.mcp_oauth import InstalledPackageMcpOAuthAdapter
from perdura.infra.plugin.package_root_store import (
    PLUGIN_PACKAGES_AREA,
    PluginPackageRootStore,
)
from perdura.infra.plugin.python_dependencies import activate_plugin_python_site
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.open_file_limit import raise_open_file_limit
from perdura.infra.process.process_broker import ProcessBroker, ProcessBrokerLost
from perdura.infra.process.process_memory import read_process_memory
from perdura.infra.resource.dashboard_assets import DASHBOARD_ASSETS_DIR
from perdura.infra.runtime.builtin_plugin_packages import (
    builtin_plugin_package_identities,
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
from perdura.infra.runtime.context_external_bootstrap import ExternalContextBootstrap
from perdura.infra.runtime.context_external_creation import LocalExternalContextCreation
from perdura.infra.runtime.context_initialization import (
    personal_context_intent,
)
from perdura.infra.runtime.context_memory_access import LocalContextMemoryAccess
from perdura.infra.runtime.context_observer_supervisor import (
    ContextObserverSupervisor,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.effects.running import RunningEffects
from perdura.infra.runtime.execution.app_shell_executor import AppShellExecutor
from perdura.infra.runtime.execution.context_shell_executor import (
    ContextShellExecutor,
)
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.execution.network_routes import (
    SessionNetworkRouteResolver,
    no_session_network_routes,
)
from perdura.infra.runtime.execution.subscription_shell_launch import (
    SubscriptionShellLaunchFactory,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    shared_task_environment_cache,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.infra.runtime.gateway.im_operation_port import CoordinatedIMOperationPort
from perdura.infra.runtime.host_restart import HostRestart, HostRestartReason
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.instance_lifecycle import (
    InstanceLifecycle,
    _open_validated_instance_lifecycle,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLockHolder,
    declare_instance_stopping,
    instance_lock_path,
)
from perdura.infra.runtime.instance_root_lease import InstanceRootLease
from perdura.infra.runtime.message_history import LocalMessageHistoryReads
from perdura.infra.runtime.outbound_sends import OutboundSends
from perdura.infra.runtime.process_scratch import ProcessScratch, open_process_scratch
from perdura.infra.runtime.provider_delivery import ProviderDeliveryResolverFactory
from perdura.infra.runtime.runtime_observer import LogAdvanceObservation
from perdura.infra.runtime.sandbox.network_egress import bind_host_configured_egress
from perdura.infra.runtime.sandbox.process_home import (
    ProcessHomeRegistry,
)
from perdura.infra.runtime.sandbox.spare_sandbox import SpareSandboxProcesses
from perdura.infra.runtime.sandbox_mode import (
    host_sandbox_mode,
    record_host_sandbox_mode,
)
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.infra.runtime.shutdown_debt import (
    ShutdownDebtPublication,
    ShutdownDebtRecord,
    reclaim_shutdown_debt,
)
from perdura.infra.runtime.stop_budget import (
    HOST_STOP_BROKER_CEILING_SECONDS,
    HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS,
    HOST_STOP_DEADLINE_SECONDS,
    HOST_STOP_ESCALATION_RESERVE_SECONDS,
    HOST_STOP_INTERPRETER_EXIT_CEILING_SECONDS,
    HOST_STOP_PROCESS_HOME_CEILING_SECONDS,
)
from perdura.infra.runtime.tree_discard import TreeDiscard
from perdura.infra.runtime.unreferenced_secrets import (
    delete_left_secrets,
    delete_unreferenced_secrets_once,
)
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
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.resolution import BuiltContext
from perdura.kernel.execution.profile_config import OTelConfig
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    OperationId,
    RuntimeComponentId,
)
from perdura.primitive.object_identity import ObjectKind, new_object_id
from pydantic import BaseModel


class ShutdownClock:
    """One shared origin for ``shutdown_deadline``, marked at the first stop request.

    A shutdown releases what it holds or states what it kept. A resident HTTP host
    bounds its own connection drain (``http_server.py``'s
    ``timeout_graceful_shutdown``) before this module's teardown ever starts
    running -- the ASGI lifespan shutdown event that reaches
    :func:`_open_host`'s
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
        self._on_stop: Callable[[], None] | None = None

    def on_stop(self, declare: Callable[[], None]) -> None:
        """Call ``declare`` once, when a stop without a new Host begins."""

        self._on_stop = declare
        if self._marked_at is not None and self._restart is None:
            declare()

    def mark(self) -> None:
        self._provider_stop.set()
        if self._marked_at is None:
            self._marked_at = monotonic()
            if self._on_stop is not None and self._restart is None:
                self._on_stop()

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
    process_registry: ProcessRegistry
    runtime_diagnostic_sink: RuntimeDiagnosticSink
    # What the first request to each provider needs, not loaded yet.
    provider_implementations: tuple[Callable[[], object], ...]


@dataclass(frozen=True)
class _HostOpening:
    """What a caller states about the Host it opens."""

    config: BaseModel | None
    store_root: Path
    shutdown_deadline: float
    shutdown_clock: ShutdownClock
    backend_server_state: BackendServerState
    dashboard_port: int
    package_mcp_oauth_port: PackageMcpOAuthServerPort | None
    plugin_package_roots: PluginPackageRootStore | None
    app_shell_invocation: RunAppShellInvocation | None
    network_routes: SessionNetworkRouteResolver
    auto_install_dependencies: bool


@dataclass(frozen=True)
class _ValidatedHost:
    """One opening after its configuration is resolved and its store is held."""

    opening: _HostOpening
    runtime_id: str
    paths: PerduraPaths
    bootstrap: FinalBootstrapConfig
    otel: OTelConfig
    security: SecurityConfig
    upstream_proxy: TaskEgressUpstreamProxy | None
    environment: HostExecutionSnapshot
    inspection: InstanceStoreInspection


@dataclass(frozen=True)
class _HostProcesses:
    """The root lease, the cache and the process broker one Host holds."""

    root_lease: InstanceRootLease
    cache: InstanceCache
    package_roots: PluginPackageRootStore
    builtin_packages: tuple[PluginPackage, ...]
    scratch: ProcessScratch
    registry: ProcessRegistry
    broker: ProcessBroker
    outstanding: ShutdownDebtPublication
    chromium: PlaywrightProbeResult
    boundary: ResolvedProcessBoundary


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

    @asynccontextmanager
    async def open(
        self,
        *,
        config: BaseModel | None,
        store_root: Path,
        backend_server_state: BackendServerState,
        shutdown_deadline: float | None = None,
        shutdown_clock: ShutdownClock | None = None,
    ) -> AsyncIterator[ApplicationServices]:
        async with self.open_http(
            config=config,
            store_root=store_root,
            shutdown_deadline=(
                HOST_STOP_DEADLINE_SECONDS
                if shutdown_deadline is None
                else shutdown_deadline
            ),
            shutdown_clock=shutdown_clock,
            backend_server_state=backend_server_state,
        ) as opened:
            active_startup().emit_host_spans()
            yield opened.services

    def open_http(
        self,
        *,
        config: BaseModel | None,
        store_root: Path,
        shutdown_deadline: float,
        shutdown_clock: ShutdownClock | None = None,
        backend_server_state: BackendServerState,
        auto_install_dependencies: bool = True,
    ) -> AbstractAsyncContextManager[OpenedHttpApplication]:
        return _open_composed_application(
            _HostOpening(
                config=config,
                store_root=store_root,
                shutdown_deadline=shutdown_deadline,
                shutdown_clock=shutdown_clock or ShutdownClock(),
                backend_server_state=backend_server_state,
                dashboard_port=self._dashboard_port,
                package_mcp_oauth_port=self._package_mcp_oauth_port,
                plugin_package_roots=self._plugin_package_roots,
                app_shell_invocation=self._app_shell_invocation,
                network_routes=self._task_session_network_route_resolver,
                auto_install_dependencies=auto_install_dependencies,
            )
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


@asynccontextmanager
async def _open_composed_application(
    opening: _HostOpening,
) -> AsyncIterator[OpenedHttpApplication]:
    if opening.shutdown_deadline <= 0:
        raise ValueError(
            "application_host.py:_open_composed_application: shutdown deadline "
            f"must be positive; shutdown_deadline={opening.shutdown_deadline!r}"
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
            paths = build_instance_paths(
                repo_root=Path.cwd(), instance_dir=opening.store_root
            )
            bootstrap = resolve_final_bootstrap_config(
                opening.config,
                paths=paths,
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
            listen_origin=(
                f"http://127.0.0.1:{opening.dashboard_port}"
                if opening.dashboard_port > 0
                else None
            ),
            product_version=resolve_product_version(),
        )
        try:
            async with hold_validated_instance_store(
                instance_root=paths.instance_dir,
                holder=holder,
            ) as inspection:
                store_open.stop()
                opening.shutdown_clock.on_stop(
                    partial(
                        declare_instance_stopping,
                        instance_lock_path(paths.instance_dir),
                        holder,
                    )
                )
                async with _open_host_processes(
                    _ValidatedHost(
                        opening=opening,
                        runtime_id=holder.runtime_id,
                        paths=paths,
                        bootstrap=bootstrap,
                        otel=otel,
                        security=security,
                        upstream_proxy=task_egress_proxy.proxy,
                        environment=host_environment,
                        inspection=inspection,
                    )
                ) as application:
                    yield application
        finally:
            store_open.stop()


@asynccontextmanager
async def _open_host_processes(
    validated: _ValidatedHost,
) -> AsyncIterator[OpenedHttpApplication]:
    opening = validated.opening
    clock = opening.shutdown_clock
    instance_root = validated.paths.instance_dir
    await to_thread.run_sync(activate_plugin_python_site, instance_root)
    builtin_sources = await to_thread.run_sync(shipped_builtin_plugin_packages)

    def instance_root_lost(failure: InstanceRootUnavailableError) -> None:
        clock.stop_to_restart(HostRestartReason.INSTANCE_ROOT_LOST, str(failure))

    def process_broker_lost(failure: ProcessBrokerLost) -> None:
        clock.stop_to_restart(HostRestartReason.PROCESS_BROKER_LOST, str(failure))

    with (
        InstanceRootLease(instance_root, on_lost=instance_root_lost) as root_lease,
        InstanceCache.open(
            instance_cache_root(instance_root),
            root_lease=root_lease,
            keep={
                PLUGIN_DECLARATIONS_AREA: retained_declaration_keys(
                    instance_cache_root(instance_root)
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
            PluginPackageRootStore(instance_cache)
            if opening.plugin_package_roots is None
            else opening.plugin_package_roots
        )
        # What a killed Host left running would go on beside this one.
        await reclaim_shutdown_debt(
            instance_root, reclaim_timeout=opening.shutdown_deadline
        )
        outstanding = await to_thread.run_sync(
            partial(ShutdownDebtPublication, instance_root, root_lease=root_lease)
        )
        record = await to_thread.run_sync(outstanding.of_processes)
        process_scratch = holds.enter_context(open_process_scratch(instance_cache))
        async with ProcessBroker.running(
            on_lost=process_broker_lost, record=record
        ) as process_broker:
            process_registry = ProcessRegistry(
                process_broker,
                on_refused=clock.restart_on_broker_refusal,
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
                    instance_root,
                    host_sandbox_mode(
                        process_boundary, runtime_id=validated.runtime_id
                    ),
                )
                builtin_packages = holds.enter_context(
                    open_builtin_plugin_package_snapshot(package_roots, builtin_sources)
                )
                # The same signal mark() sets. Lifespan and request work inherit
                # it here, including a factory exit that never enters uvicorn.
                with bind_provider_stop(clock.provider_stop):
                    async with _open_host(
                        validated,
                        _HostProcesses(
                            root_lease=root_lease,
                            cache=instance_cache,
                            package_roots=package_roots,
                            builtin_packages=builtin_packages,
                            scratch=process_scratch,
                            registry=process_registry,
                            broker=process_broker,
                            outstanding=outstanding,
                            chromium=chromium,
                            boundary=process_boundary,
                        ),
                    ) as application:
                        yield application
            finally:
                clock.mark()
                with CancelScope(shield=True):
                    await process_broker.aclose(
                        timeout=clock.remaining(opening.shutdown_deadline)
                    )


@asynccontextmanager
async def _open_host(
    validated: _ValidatedHost, processes: _HostProcesses
) -> AsyncIterator[OpenedHttpApplication]:
    opening = validated.opening
    clock = opening.shutdown_clock
    paths = validated.paths
    bootstrap = validated.bootstrap
    root_lease = processes.root_lease
    package_roots = processes.package_roots
    tree_discard = TreeDiscard(processes.cache, instance_root=paths.instance_dir)
    context_runtime_cache = processes.cache.area(CONTEXT_RUNTIME_CACHE_AREA)
    app_commands = AppCommandDispatcher(opening.app_shell_invocation)
    host_egress = bind_host_configured_egress(validated.upstream_proxy)
    storage = ConfigStore(paths)
    (
        plugin_registry,
        package_archive,
        github_marketplace_source,
    ) = prepare_host_plugin_registry(
        chromium=processes.chromium,
        package_roots=package_roots,
        process_scratch=processes.scratch,
        external_catalog_cache=processes.cache.area(EXTERNAL_CATALOG_AREA),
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
        security=validated.security,
        process_boundary=processes.boundary,
        bootstrap=bootstrap,
        paths=paths,
        host_environment=validated.environment,
        process_registry=processes.registry,
        tree_discard=tree_discard,
        context_runtime_cache=context_runtime_cache,
        process_scratch=processes.scratch,
    )
    mcp_sign_in = HostMcpSignIn()
    plugin_context_factory = PluginContextFactory(
        plugin_registry=plugin_registry,
        driver_registry=driver_registry,
        secret_service=config_service,
        shell_runtime=shell_runtime,
        egress=host_egress,
        mcp_sign_in=mcp_sign_in,
    )
    plugin_loader = partial(
        load_plugins, plugin_context_factory(None), processes.builtin_packages
    )
    with active_startup().phase(RuntimeStartupPhaseName.PROVIDER_INIT):
        await to_thread.run_sync(plugin_loader, abandon_on_cancel=False)
    builtin_package_identities = builtin_plugin_package_identities(
        processes.builtin_packages
    )
    spare_processes = SpareSandboxProcesses(
        registry=processes.registry,
        capacity=effective_security.sandbox_spare_processes,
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
            await _close_host_processes(
                validated, processes, spare_processes, process_home_registry
            )

    async def release_on_root_loss() -> None:
        await root_lease.invalidated.wait()
        await root_lease.released.wait()
        with CancelScope(shield=True):
            try:
                await release_resources()
            except Exception:
                logger.exception("[instance_root] Host resource release failed")

    def control_plane_faulted(error: BaseException) -> None:
        clock.stop_to_restart(
            HostRestartReason.CONTROL_PLANE_FAULTED,
            f"{type(error).__name__}: {error}",
        )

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
            clock.mark()

    try:
        host = HostServices(
            runtime_id=validated.runtime_id,
            dashboard_url=dashboard_ui_url("127.0.0.1", opening.dashboard_port),
            bootstrap=bootstrap,
            config=config_service,
            secret_backend=secret_backend,
            security=effective_security,
            registry=plugin_registry,
            driver_registry=driver_registry,
            plugin_context_factory=plugin_context_factory,
            package_roots=package_roots,
            package_archive=package_archive,
            marketplace=github_marketplace_source,
            asset_grants=SignedPluginAssetGrantAuthority.create(),
            mcp_sign_in=mcp_sign_in,
            builtin_identities=builtin_package_identities,
            environment=validated.environment,
            process_boundary=processes.boundary,
            process_registry=processes.registry,
            process_homes=process_home_registry,
            spare_processes=spare_processes,
            task_environments=task_environment_registry,
            context_runtime_cache=context_runtime_cache,
            tree_discard=tree_discard,
            egress=host_egress,
            upstream_proxy=validated.upstream_proxy,
            network_routes=opening.network_routes,
            app_commands=app_commands,
            approval_grants=HostApprovalGrants(),
            activity=activity,
            diagnostics=runtime_diagnostic_sink,
            capture=trace_capture_binding,
            shutdown_deadline=opening.shutdown_deadline,
            shutdown_clock=clock,
            restart_for_dependencies=partial(
                clock.stop_to_restart, HostRestartReason.PLUGIN_DEPENDENCIES_INSTALLED
            ),
            auto_install_dependencies=opening.auto_install_dependencies,
        )
        async with (
            _open_validated_instance_lifecycle(
                root_lease=root_lease,
                on_control_plane_fault=control_plane_faulted,
                instance_root=paths.instance_dir,
                inspection=validated.inspection,
                observer=CombinedLogAdvanceObserver(LogAdvanceObservation(), activity),
                mailbox_capacity=bootstrap.runtime.mailbox_queue_maxsize,
                runtime_operation_timeout_seconds=bootstrap.runtime.execution.runtime_operation_timeout_seconds,
                sandbox=bootstrap.runtime.security.sandbox,
                approval=bootstrap.runtime.security.approval,
                network=bootstrap.runtime.security.network,
                host_environment=validated.environment,
                capability_factory=partial(_open_live_host, host),
            ) as opened,
            mark_stop_on_exit(),
        ):
            store_recover.stop()
            lifecycle = opened.lifecycle
            instance_state_provider.bind(lifecycle)
            tracing_config = TracingCaptureRuntimeConfig(
                trace_enabled=lifecycle.state.settings.trace_enabled,
                retention_max_traces=lifecycle.state.settings.retention_max_traces,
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
                        host_runtime_id=validated.runtime_id,
                    )
                )
            )
            runtime_diagnostic_sink.bind(
                runtime_diagnostic_store, latest=runtime_diagnostic_store
            )
            observation = _build_host_observation(
                instance_root=paths.instance_dir,
                lifecycle=lifecycle,
                contexts=opened.capabilities.context.actors,
                registry=plugin_registry,
                max_records=tracing_config.retention_max_diagnostics * 20,
                storage_guard=root_lease.require,
            )
            async with open_trace_capture(
                otel=validated.otel,
                tracing=tracing_config,
                instance_dir=paths.instance_dir,
                capture_binding=trace_capture_binding,
            ) as span_reader:
                services = await _build_application_services(
                    host,
                    opening,
                    lifecycle,
                    opened.capabilities,
                    storage=storage,
                    span_reader=span_reader,
                    runtime_diagnostic_store=runtime_diagnostic_store,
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
                                context_configurations=opened.capabilities.context.configurations,
                                im_accounts=opened.capabilities.scoped_im_runtime,
                            ),
                            public_base_url=bootstrap.public_base_url,
                            root_lease=root_lease,
                            process_registry=processes.registry,
                            runtime_diagnostic_sink=runtime_diagnostic_sink,
                            provider_implementations=plugin_registry.provider_registry.implementations(
                                chain=INSTANCE_CONFIGURATION_CHAIN
                            ),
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
            with move_on_after(
                min(
                    HOST_STOP_INTERPRETER_EXIT_CEILING_SECONDS,
                    clock.remaining(opening.shutdown_deadline),
                ),
                shield=True,
            ):
                await activity.aclose()


async def _close_host_processes(
    validated: _ValidatedHost,
    processes: _HostProcesses,
    spare_processes: SpareSandboxProcesses,
    process_homes: ProcessHomeRegistry,
) -> None:
    opening = validated.opening
    opening.shutdown_clock.mark()
    deadline_at = current_time() + opening.shutdown_clock.remaining(
        opening.shutdown_deadline
    )
    # A spare holds no Task and is not a debt of this stop: it is ended before
    # the release evidence is taken, so a clean stop records and writes nothing.
    with move_on_after(
        min(HOST_STOP_ESCALATION_RESERVE_SECONDS, _remaining_seconds(deadline_at)),
        shield=True,
    ):
        await spare_processes.aclose()
    try:
        publication = processes.outstanding
        before_release = ShutdownDebtRecord(
            processes=processes.broker.snapshot_release_identities(),
            entries=process_homes.unreleased_namespaces(),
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
            process_grace = min(
                HOST_STOP_ESCALATION_RESERVE_SECONDS,
                _remaining_seconds(deadline_at),
            )
            with move_on_after(process_grace, shield=True):
                await processes.registry.shutdown_all(grace_s=process_grace)
        finally:
            try:
                # Broker close escalates even when its waiting budget is exhausted.
                with CancelScope(shield=True):
                    await processes.broker.aclose(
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
                    await process_homes.aclose()
    report = ShutdownDebtRecord(
        processes=processes.broker.unreleased_identities(),
        entries=process_homes.unreleased_namespaces(),
    )
    # Confirmed release clears the statement; what stayed is restated.
    if not publication.publish(report):
        logger.warning(
            "[application_host] final shutdown resource evidence publication unconfirmed"
        )
    if not report.is_clean:
        logger.warning("[application_host] shutdown retained resources: {}", report)


@dataclass(frozen=True)
class _LiveHost:
    """The Instance and Context services while their supervisors run."""

    instance: InstancePluginServices
    context: ContextServices
    context_deletion: ContextDeletionUseCases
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
    host: HostServices, runtime: InstanceLifecycle, instance: InstancePluginServices
) -> AsyncIterator[ContextServices]:
    async with AsyncExitStack() as resources:
        context_packages = await resources.enter_async_context(
            compose_context_packages(
                host,
                runtime,
                instance.plugins,
                now_at_once=lambda context_id: owners.actors.now_at_once(context_id),
            )
        )
        owners = await compose_context_owners(
            host, runtime, instance.plugins, context_packages
        )
        memory_runtimes = await resources.enter_async_context(
            MemoryRuntimes(
                materializer=context_packages,
                access=LocalContextMemoryAccess(
                    directories=owners.actors.directories,
                    contexts=owners.actors,
                    instance_state=lambda: runtime.state,
                    configurations=owners.configurations,
                    coordinator=owners.admission,
                ),
                secret_backend=host.secret_backend,
                directories=owners.actors.directories,
                cleanup_timeout_seconds=host.shutdown_deadline,
                stop_clock=host.shutdown_clock,
            )
        )
        context = compose_context_services(
            host, runtime, instance, owners, memory_runtimes
        )
        resources.push_async_callback(context.closed_child_figures.aclose)
        host.diagnostics.listen(
            _ProviderRetryHint(owners.actors, from_thread.current_token(), get_ident())
        )
        async with owners.actors.running():
            # Before any owner opens, so no Context composes an obsolete pin.
            repin_started = monotonic()
            await ContextBuiltinRepin(
                runtime=owners.actors,
                catalog=runtime,
                registry=host.registry,
                diagnostics=host.diagnostics,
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
                builtin_packages=host.builtin_identities,
            )
            await context.execution_authorities.provisioning.create(intent)
            yield context


@asynccontextmanager
async def _open_live_host(
    host: HostServices, runtime: InstanceLifecycle
) -> AsyncIterator[_LiveHost]:
    instance = await compose_instance_plugin_services(
        host,
        runtime,
        context_configurations=lambda: context.configurations,
        contexts=lambda: context.actors,
        subscribe_changes=lambda: context.actors.subscribe_changes(),
    )
    async with _open_context_services(host, runtime, instance) as context:
        plugin_agent = PluginAgentUseCases(
            instance.plugins,
            context.runtime,
            catalog=PluginCatalogPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, catalog_identity="plugins"
            ),
            contexts=context.actors,
            configurations=context.configurations,
            deadline_factory=runtime.new_deadline,
        )
        email_configuration, email = compose_email_services(
            host, context, instance.settings
        )
        im_runtime, scoped_im_runtime, enrich_committed_im_event = compose_im_services(
            host, runtime, context, setup=instance.setup
        )
        delivery_secrets, prepare_email_lease = compose_delivery_context_callbacks(
            host, runtime, context, email=email, residencies=lambda: residencies
        )
        try:
            await end_runtimes_of_an_earlier_host(runtime)
            async with im_runtime:
                for profile in runtime.state.gateways.profiles:
                    if (
                        profile.owner.scope is OwnerScopeKind.INSTANCE
                        and (not profile.retired)
                        and supports_restored_im_adapter(
                            host.registry, profile.platform
                        )
                    ):
                        await im_runtime.restore(profile)
                coordinated_im_operations = CoordinatedIMOperationPort(
                    setup=instance.setup,
                    transport=im_runtime,
                    gateway_specs=host.registry,
                )
                providers = ProviderDeliveryResolverFactory(
                    im=scoped_im_runtime,
                    email=email,
                    gateway_specs=host.registry.list_gateway_specs(),
                ).build()
                outbound = OutboundSends(
                    runtime=context.runtime,
                    providers=providers,
                    resources=ContextDeliveryResourceReader(context.runtime),
                    transports=context.runtime.transports,
                    secret_resolvers=delivery_secrets,
                )
                python_runtime = compose_context_python_runtime(
                    host,
                    runtime,
                    instance,
                    context,
                    plugin_agent=plugin_agent,
                    scoped_im_runtime=scoped_im_runtime,
                    coordinated_im_operations=coordinated_im_operations,
                    email=email,
                )
                schedule = DurableScheduleExecutor(
                    runtime=context.runtime,
                    diagnostic_sink=host.diagnostics,
                    clock=SystemScheduleClock().now,
                    idle_maintenance=context.runtime.conversations.reconcile_idle_maintenance,
                    refused_inputs=context.refused_inputs,
                )
                running_effects = RunningEffects()
                execution = compose_context_scheduler(
                    host, runtime, context, python_runtime, running_effects
                )
                context_shell = ContextShellExecutor(
                    runtime=context.runtime,
                    coordinator=context.admission,
                    configurations=context.configurations,
                    filesystems=context.execution_authorities.filesystems,
                    launch=SubscriptionShellLaunchFactory(
                        instance_root=host.instance_root,
                        profiles=instance.sandbox_profile,
                        process_boundary=host.process_boundary,
                        context_runtime_cache=host.context_runtime_cache,
                    ),
                    secret_backend=host.secret_backend,
                    approval_grants=host.approval_grants,
                    connections=python_runtime.connections,
                    host_environment=host.environment,
                    host_execution=host.security.host_execution,
                    upstream_proxy=host.upstream_proxy,
                )
                app_shell = AppShellExecutor(
                    runtime=context.runtime,
                    coordinator=context.admission,
                    configurations=context.configurations,
                    shell=context_shell,
                    running=running_effects,
                    instance_root=host.instance_root,
                )
                host.app_commands.bind_default_runner(app_shell)
                context_observers = compose_context_observers(
                    host,
                    context,
                    schedule=schedule,
                    outbound=outbound,
                    ingress=CommunicationIngressService(
                        context.runtime,
                        workspaces=context.inbound_workspaces,
                        approval_grants=host.approval_grants,
                        always_allow=AlwaysAllowSettings(runtime),
                        refused_inputs=context.refused_inputs,
                    ),
                    owns_live_operation=lambda operation_id: (
                        app_shell.owns_operation(operation_id)
                        or instance.dependency_installation.owns_operation(operation_id)
                    ),
                )
                (
                    run_closing,
                    residencies,
                    context_deletion,
                    recorded_creations,
                    webhook_deliveries,
                ) = compose_context_lifecycle_services(
                    host,
                    runtime,
                    context,
                    execution=execution,
                    scoped_im_runtime=scoped_im_runtime,
                    context_observers=context_observers,
                    enrich_committed_im_event=enrich_committed_im_event,
                )
                email_restore = partial(
                    retry_email_restores,
                    runtime=runtime,
                    email=email,
                    configuration=email_configuration,
                    contexts=context.actors,
                    connections=EmailConnectionUseCases(runtime),
                    prepare_lease=prepare_email_lease,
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
                    # Before the cascade, which closes only what is ready.
                    await recorded_creations.finish_all()

                    async def lifecycle(context_id: ContextId) -> ContextLifecycle:
                        now = await context.actors.now(context_id)
                        return now.record.lifecycle

                    await run_closing.repair_closed_ancestors(lifecycle)
                    context_tasks.start_soon(residencies.run)
                    context_tasks.start_soon(
                        partial(
                            delete_left_secrets,
                            host.secret_backend,
                            instance=runtime,
                            contexts=context.actors,
                        )
                    )
                    # A version switch may still return to the version before,
                    # which reads what this would delete.
                    if not instance_upgrade_snapshot_root(host.instance_root).exists():
                        context_tasks.start_soon(
                            partial(
                                delete_unreferenced_secrets_once,
                                host.secret_backend,
                                instance=runtime,
                                contexts=context.actors,
                                retired_receipts=instance_secrets_operations_path(
                                    host.instance_root
                                ),
                            )
                        )
                    context_tasks.start_soon(webhook_deliveries.run)
                    context_tasks.start_soon(host.tree_discard.run)
                    context_tasks.start_soon(instance.dependency_installation.run)
                    if unrestored_email:
                        context_tasks.start_soon(email_restore, unrestored_email)
                    try:
                        yield _LiveHost(
                            instance=instance,
                            context=context,
                            context_deletion=context_deletion,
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
    ) -> BuiltContext:
        return await self.configurations.plugin_configuration(context_id, inference_id)

    async def require_context_access(self, context_id: ContextId) -> None:
        await self.configurations.require_context_access(context_id)

    def runtime_for(self, configuration: BuiltContext) -> ContextRuntimeView:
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
    host: HostServices,
    opening: _HostOpening,
    lifecycle: InstanceLifecycle,
    live: _LiveHost,
    *,
    storage: ConfigStore,
    span_reader: SpanFileReader | None,
    runtime_diagnostic_store: RuntimeDiagnosticFileStore,
    observation: HostObservation,
) -> ApplicationServices:
    context = live.context
    authorities = context.execution_authorities
    settings = live.instance.settings
    plugins = live.instance.plugins
    runtime_queries = LocalRuntimeQueryAdapter(
        config=host.config,
        runtime=lifecycle,
        settings=settings,
        process_boundary=host.process_boundary,
    )
    observability_reads = LocalObservabilityReadAdapter(
        runtime=context.runtime,
        settings=settings,
        process_boundary=host.process_boundary,
        span_reader=span_reader,
        runtime_diagnostic_store=runtime_diagnostic_store,
        store_usage=StoreUsageReader(
            instance_root=host.instance_root,
            directory=lambda: lifecycle.state.contexts,
            shared_task_environment_root=shared_task_environment_cache(
                host.instance_root
            ).root,
        ),
        usage_path=resolve_usage_file_path(host.instance_root),
        startup=active_startup(),
        resolve_capability=host.registry.resolve_provider_capability,
        host_runtime_id=host.runtime_id,
        context_opened_at=live.context_observers.opened_at,
    )
    observability_query_provider = ObservabilityQueryProvider(observability_reads)
    instance_reports = InstanceReports(
        reads=observability_reads,
        directory=lambda: lifecycle.state.contexts,
        buckets=observation.usage_buckets,
        samples=observation.resource_samples,
    )
    mcp_oauth = McpOAuthApplicationService(
        state_store=JsonFileMcpOAuthStateStore(
            instance_mcp_oauth_state_path(host.instance_root), clock=time
        ),
        resolver=CompositeMcpOAuthServerResolver(
            ownerless=OwnerlessMcpOAuthServerResolver(plugins),
            package=PackageMcpOAuthServerResolver(
                opening.package_mcp_oauth_port
                if opening.package_mcp_oauth_port is not None
                else InstalledPackageMcpOAuthAdapter(
                    plugins=plugins,
                    package_archive=host.package_archive,
                    registry=host.registry,
                )
            ),
        ),
        secrets=settings,
        access_tokens=PersonalContextSecrets(
            coordinator=context.admission,
            writer=ContextSecretWriter(
                instance=context.runtime,
                contexts=context.runtime,
                commands=context.runtime.commands,
                settings=settings,
                component=RuntimeComponentId("mcp-oauth"),
            ),
            configurations=context.configurations,
        ),
        client_factory=httpx.AsyncClient,
        clock=time,
    )
    host.mcp_sign_in.bind(mcp_oauth, lifecycle)
    context_creation = LocalExternalContextCreation(
        secrets=host.secret_backend,
        folders=workspace_folder_policy(host.instance_root),
        directory=lambda: lifecycle.state.contexts,
        contexts=context.actors,
        reads=authorities.reads,
        commands=authorities.commands,
        coordinator=context.admission,
        configurations=context.configurations,
        provisioning=authorities.provisioning,
        bootstrap=ExternalContextBootstrap(
            runtime=authorities.operator,
            queries=context.configurations,
            contexts=context.actors,
            plugins=plugins,
            context_plugins=context.plugins,
            files=context.files,
        ),
        instance_root=host.instance_root,
        clock=lifecycle.command_time,
        deadline=lifecycle.new_deadline,
    )
    await context_creation.reconcile()

    async def write_inference_archive(
        context_id: ContextId, inference_id: InferenceAddress, output: Path
    ) -> None:
        ready_context_entry(lifecycle.state.contexts, context_id)

        def write() -> None:
            with context.actors.reading_store(context_id):
                write_inference_diagnostic_bundle(
                    host.instance_root, context_id, inference_id, output
                )

        # What must be masked is read before the store of the Context is held.
        async with secrets_at_hand(
            partial(stored_secret_values, instance_secrets_dir(host.instance_root))
        ):
            await to_thread.run_sync(write)

    return ApplicationServices(
        activity=ContextActivityUseCases(context.activity),
        context_creation=context_creation,
        context_completion=ContextCompletionUseCases(
            authorities.operator,
            lambda _context_id: context.actors.message_definitions,
        ),
        work_items=WorkItemUseCases(
            runtime=authorities.operator,
            reopen_reclaimed=ReclaimedWorkspaceMessages(authorities.operator),
        ),
        history=MessageHistoryUseCases(
            LocalMessageHistoryReads(instance=lifecycle, contexts=context.actors)
        ),
        diagnostics=DiagnosticsQueries(
            observability_query_provider,
            instance_reports=instance_reports,
            write_inference_archive=write_inference_archive,
        ),
        contexts=context.service,
        context_settings=context.settings,
        context_plugins=context.plugins,
        context_lifecycle=context.lifecycle,
        context_deletion=live.context_deletion,
        context_exports=context.exports,
        code_runs=context.code_runs,
        search=context.search,
        plugin_library_runtime=context.runtime,
        runtime=context.runtime,
        setup=SetupApplicationService(live.instance.setup),
        health=HealthService(
            plugin_registry=host.registry,
            storage=storage,
            setup_service=live.instance.setup,
            dashboard_assets_dir=DASHBOARD_ASSETS_DIR,
            runtime_state=lambda: lifecycle.state,
            runtime_fault=lambda: lifecycle.control_plane_fault,
            unavailable_contexts=context.actors.unavailable_owners,
            process_boundary=host.process_boundary,
        ),
        runtime_queries=runtime_queries,
        channels=context.channels,
        interactions=context.interactions,
        secret_interactions=context.secret_interactions,
        files=context.files,
        events=context.events,
        memory=context.memory,
        updates=UpdateUseCases(
            summary_provider=RecentReleaseLookup(),
            version_provider=lambda: version("perdura"),
        ),
        webhooks=WebhookUseCases(),
        plugin_ports=PluginPortUseCases(
            host.registry,
            host.asset_grants,
            _ContextPluginPortRuntime(lifecycle, context.configurations),
            resolve_confined_dashboard_asset,
            partial(context_app_data_dir, host.instance_root),
            app_commands=host.app_commands,
        ),
        plugins=plugins,
        settings=settings,
        backend=build_local_backend_application_service(
            config=host.config,
            runtime=lifecycle,
            settings=settings,
            server_state=opening.backend_server_state,
            process_boundary=host.process_boundary,
        ),
        provider_configuration=ProviderConfigurationService(
            registry=host.registry,
            settings=settings,
            runtime=lifecycle,
            read_price=lambda provider, model_name: read_model_price_off_loop(
                provider,
                model_name,
                resolve_capability=host.registry.resolve_provider_capability,
            ),
        ),
        mcp_oauth=mcp_oauth,
    )


__all__ = ["DefaultApplicationServicesFactory"]
