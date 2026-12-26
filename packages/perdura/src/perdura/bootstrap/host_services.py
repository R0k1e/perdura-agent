"""What every composition of one open Host shares."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.process_environment import HostExecutionSnapshot
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.app.app_command_ports import AppCommandDispatcher
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.config.service import ConfigService
from perdura.app.mcp_oauth_use_cases import HostMcpSignIn
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.external_catalog.github_marketplace_source import (
    GithubMarketplaceCatalogSource,
)
from perdura.infra.plugin.install import PluginContextFactory
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.builtin_plugin_packages import BuiltinPluginPackageIdentity
from perdura.infra.runtime.execution.network_routes import SessionNetworkRouteResolver
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.spare_sandbox import SpareSandboxProcesses
from perdura.infra.runtime.tree_discard import TreeDiscard
from perdura.infra.telemetry.otel import BindableLocalTraceCapture
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.operation.stop_clock import SharedStopClock


@dataclass(frozen=True)
class HostServices:
    """The process, Plugin and configuration services of one open Host."""

    runtime_id: str
    dashboard_url: str
    bootstrap: FinalBootstrapConfig
    config: ConfigService
    secret_backend: SecretOperationBackend
    # The configured policy with the host execution the process boundary allows.
    security: SecurityConfig

    registry: PluginRegistry
    driver_registry: RuntimeDriverRegistry
    plugin_context_factory: PluginContextFactory
    package_roots: PluginPackageRootStore
    package_archive: CanonicalPluginArchiveAdapter
    marketplace: GithubMarketplaceCatalogSource
    asset_grants: SignedPluginAssetGrantAuthority
    mcp_sign_in: HostMcpSignIn
    builtin_identities: frozenset[BuiltinPluginPackageIdentity]

    environment: HostExecutionSnapshot
    process_boundary: ResolvedProcessBoundary
    process_registry: ProcessRegistry
    process_homes: ProcessHomeRegistry
    spare_processes: SpareSandboxProcesses
    task_environments: TaskEnvironmentRegistry
    context_runtime_cache: CacheArea
    tree_discard: TreeDiscard
    egress: HostConfiguredEgressFactory
    upstream_proxy: TaskEgressUpstreamProxy | None
    network_routes: SessionNetworkRouteResolver

    app_commands: AppCommandDispatcher
    approval_grants: HostApprovalGrants
    activity: LogAdvanceHub
    diagnostics: BindableRuntimeDiagnosticSink
    capture: BindableLocalTraceCapture
    shutdown_deadline: float
    shutdown_clock: SharedStopClock
    # Stops this Host so a new one loads the dependencies just installed.
    restart_for_dependencies: Callable[[str], None]
    # Normal Host starts install missing dependencies the Instance uses once;
    # update open-checks (`--check-and-stop`) stay read-only for packages.
    auto_install_dependencies: bool

    @property
    def instance_root(self) -> Path:
        return self.config.instance_dir
