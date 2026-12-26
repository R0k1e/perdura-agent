"""Plugin use cases application authority."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.context import StepKernelCtx
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    boundary_result,
)
from perdura.app.config.service import ConfigService
from perdura.app.plugin import (
    activation,
    catalog_view,
    configuration,
    dashboard,
    external,
    gateway,
    library,
    skills,
)
from perdura.app.plugin import (
    catalog as catalog_family,
)
from perdura.app.plugin.activation import PluginRuntimeLifecycle
from perdura.app.plugin.catalog import (
    PluginCatalogRuntime,
    PluginLibraryRuntime,
)
from perdura.app.plugin.configuration import InstancePluginConfigCommands
from perdura.app.plugin.dependency_installation import (
    PluginDependencyInstallation,
    UnavailablePluginDependencyInstallation,
)
from perdura.app.plugin.external import (
    ExternalPluginCatalogPort,
    ExternalPluginCatalogSnapshot,
    ExternalPluginPackagePlan,
    ExternalPluginSearchPlan,
    UnavailableExternalPluginCatalog,
)
from perdura.app.plugin.package import (
    CapturedPluginSource,
    PluginDependencyValidator,
    PluginPackageArchive,
)
from perdura.app.plugin_asset_access import PluginAssetGrantAuthority
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.contracts.dashboard.plugins import (
    DashboardPluginCatalogView,
    DashboardPluginConfigView,
    DashboardPluginDependencyView,
    DashboardPluginDetailView,
    DashboardPluginOptionsCatalogView,
    DashboardPluginPortListView,
    PluginExternalCandidateId,
    PluginExternalCandidatesView,
    PluginExternalSource,
    ToolDirectoryCatalogView,
)
from returns.result import Result

if TYPE_CHECKING:
    from perdura.app.settings_use_cases import SettingsUseCases


class PluginUseCases:
    """Compose Plugin application families over the shared Host dependencies."""

    def __init__(
        self,
        registry: PluginRegistry,
        config: ConfigService,
        settings: SettingsUseCases,
        setup: SetupDashboardPort,
        runtime_lifecycle: PluginRuntimeLifecycle,
        package_archive: PluginPackageArchive,
        asset_grants: PluginAssetGrantAuthority,
        dependency_validator: PluginDependencyValidator,
        external_catalog: ExternalPluginCatalogPort | None = None,
        dependency_installation: PluginDependencyInstallation | None = None,
    ) -> None:
        self._registry = registry
        self._config = config
        self._settings = settings
        self._setup = setup
        self._runtime_lifecycle = runtime_lifecycle
        self._package_archive = package_archive
        self._asset_grants = asset_grants
        self._dependency_validator = dependency_validator
        self._external_catalog = external_catalog or UnavailableExternalPluginCatalog()
        self._dependency_installation = (
            dependency_installation or UnavailablePluginDependencyInstallation()
        )
        self._instance_config = InstancePluginConfigCommands(registry, settings)

    async def dashboard_catalog(
        self,
        context: BoundaryCallContext,
        runtime: PluginLibraryRuntime,
    ) -> Result[DashboardPluginCatalogView, BoundaryError]:
        del context
        return await boundary_result(lambda: self.catalog(runtime))

    async def dashboard_options(
        self,
        context: BoundaryCallContext,
    ) -> Result[DashboardPluginOptionsCatalogView, BoundaryError]:
        del context

        async def operation() -> DashboardPluginOptionsCatalogView:
            return self.options()

        return await boundary_result(operation)

    async def dashboard_tool_directory(
        self,
        context: BoundaryCallContext,
    ) -> Result[ToolDirectoryCatalogView, BoundaryError]:
        del context

        async def operation() -> ToolDirectoryCatalogView:
            return self.tool_directory()

        return await boundary_result(operation)

    async def dashboard_config(
        self,
        context: BoundaryCallContext,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
        plugin_version: str,
    ) -> Result[DashboardPluginConfigView, BoundaryError]:
        del context
        return await boundary_result(
            lambda: self.config_view(runtime, plugin_name, plugin_version)
        )

    async def dashboard_ports(
        self,
        context: BoundaryCallContext,
        plugin_name: str,
    ) -> Result[DashboardPluginPortListView, BoundaryError]:
        del context

        async def operation() -> DashboardPluginPortListView:
            return self.ports(plugin_name)

        return await boundary_result(operation)

    async def dashboard_plugin_detail(
        self,
        context: BoundaryCallContext,
        runtime: PluginCatalogRuntime,
        name: str,
        version: str,
    ) -> Result[DashboardPluginDetailView, BoundaryError]:
        del context

        async def operation() -> DashboardPluginDetailView:
            return self.plugin_detail(
                name,
                version,
                runtime=runtime,
                warnings=await library.present_warnings(
                    self,
                    runtime,
                    dashboard.exact_package(self, name, version, runtime=runtime),
                ),
            )

        return await boundary_result(operation)

    async def dashboard_plugin_dependencies(
        self,
        context: BoundaryCallContext,
        runtime: PluginCatalogRuntime,
        name: str,
        version: str,
    ) -> Result[DashboardPluginDependencyView, BoundaryError]:
        del context

        async def operation() -> DashboardPluginDependencyView:
            return await self._dependency_installation.view(
                dashboard.exact_package(self, name, version, runtime=runtime).manifest
            )

        return await boundary_result(operation)

    async def dashboard_install_dependencies(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        name: str,
        version: str,
    ) -> Result[DashboardPluginDependencyView, BoundaryError]:
        del context

        async def operation() -> DashboardPluginDependencyView:
            return await self._dependency_installation.start(
                dashboard.exact_package(self, name, version, runtime=runtime).manifest
            )

        return await boundary_result(operation)

    async def dashboard_cancel_dependencies(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        name: str,
        version: str,
    ) -> Result[DashboardPluginDependencyView, BoundaryError]:
        del context

        async def operation() -> DashboardPluginDependencyView:
            return await self._dependency_installation.cancel(
                dashboard.exact_package(self, name, version, runtime=runtime).manifest
            )

        return await boundary_result(operation)

    async def dashboard_write_instance_config(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
        plugin_version: str,
        values: dict[str, object],
    ) -> Result[DashboardPluginConfigView, BoundaryError]:
        return await boundary_result(
            lambda: self.write_instance_config(
                runtime,
                plugin_name,
                plugin_version,
                values,
                context.idempotency_key,
            )
        )

    async def prepare_agent_external_search(
        self,
        *,
        ctx: StepKernelCtx,
        query: str | None,
        source: PluginExternalSource | None,
    ) -> ExternalPluginSearchPlan:
        return await self._external_catalog.prepare_agent_search(
            ctx=ctx, query=query, source=source
        )

    async def prepare_agent_external_package(
        self,
        *,
        ctx: StepKernelCtx,
        candidate_id: PluginExternalCandidateId,
    ) -> ExternalPluginPackagePlan:
        return await self._external_catalog.prepare_agent_package(
            ctx=ctx, candidate_id=candidate_id
        )

    def agent_external_search_view(
        self,
        runtime: PluginCatalogRuntime,
        *,
        snapshot: ExternalPluginCatalogSnapshot,
        query: str | None,
        source: PluginExternalSource | None,
    ) -> PluginExternalCandidatesView:
        return external._external_candidates_view(
            self, runtime, snapshot, query=query, source=source, kind=None
        )

    async def capture_agent_plugin_source(
        self, *, ctx: StepKernelCtx, path: str, draft_only: bool = False
    ) -> CapturedPluginSource:
        return await self._package_archive.capture_agent_source(
            ctx=ctx, path=path, draft_only=draft_only
        )

    authenticate_bridge_asset = dashboard.authenticate_bridge_asset
    exact_pinned_package = skills.exact_pinned_package
    effective_skills = skills.effective_skills
    reconcile_builtin_bindings = activation.reconcile_builtin_bindings
    dashboard_im_connections = gateway.dashboard_im_connections
    dashboard_im_presence = gateway.dashboard_im_presence
    dashboard_activate = activation.dashboard_activate
    dashboard_deactivate = activation.dashboard_deactivate
    dashboard_remove = library.dashboard_remove
    dashboard_remove_family = library.dashboard_remove_family
    dashboard_export_package = library.dashboard_export_package
    dashboard_admit_package = library.dashboard_admit_package
    dashboard_external_candidates = external.dashboard_external_candidates
    dashboard_inspect_external_plugin = external.dashboard_inspect_external_plugin
    dashboard_import_external_plugins = external.dashboard_import_external_plugins
    dashboard_im_contract = gateway.dashboard_im_contract
    dashboard_start_im_session = gateway.dashboard_start_im_session
    dashboard_im_session = gateway.dashboard_im_session
    dashboard_refresh_im_session = gateway.dashboard_refresh_im_session
    dashboard_watch_im_session = gateway.dashboard_watch_im_session
    dashboard_test_im = gateway.dashboard_test_im
    bridge_asset = dashboard.bridge_asset
    agent_list = catalog_view.agent_list
    agent_install_remote_prepared = external.agent_install_remote_prepared
    catalog = catalog_view.catalog
    prepare_agent_plugin_authoring = library.prepare_agent_authoring
    agent_install_captured = library.agent_install_captured
    admit_declared_package = library.admit_declared_package
    prepare_plugin_removal = library.prepare_plugin_removal
    agent_remove_prepared = library.agent_remove_prepared
    catalog_packages = catalog_family.catalog_packages
    require_catalog_package = catalog_family.require_catalog_package
    require_satisfied_dependencies = catalog_family.require_satisfied_dependencies
    options = dashboard.options
    tool_directory = dashboard.tool_directory
    config_view = configuration.config_view
    ports = dashboard.ports
    plugin_detail = dashboard.plugin_detail
    dashboard_plugin_asset = dashboard.dashboard_plugin_asset
    write_instance_config = configuration.write_instance_config
    read_instance_config = configuration.read_instance_config
    activate_instance = activation.activate_instance
    deactivate_instance = activation.deactivate_instance
    im_connections = gateway.im_connections
    gateway_connection_view = staticmethod(gateway.gateway_connection_view)
    im_contract = gateway.im_contract
