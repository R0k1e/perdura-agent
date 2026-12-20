"""Plugin use cases application authority."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.plugin_operations import (
    PluginExactPackageRequest,
    PluginPathRequest,
)
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.json import JsonObject
from perdura.abi.plugin.catalog import (
    PluginActivationResult,
    PluginDeactivationResult,
    PluginInstallFacts,
)
from perdura.abi.plugin.gateway import IMSetupContract, IMSetupSessionStartRequest
from perdura.abi.plugin.host_ports import PreparedEffectPort
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryAuthorization,
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    boundary_result,
)
from perdura.app.config.service import ConfigService
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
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
    ResolvedCatalogPackage,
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
    PortablePluginPackage,
)
from perdura.app.plugin.skills import EffectiveSkillPackage
from perdura.app.plugin_asset_access import PluginAssetGrantAuthority
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.setup_dashboard_service import IMProfileSnapshot, SetupDashboardPort
from perdura.contracts.dashboard.plugins import (
    DashboardIMConnectionView,
    DashboardIMPresenceView,
    DashboardIMSetupSessionStatusView,
    DashboardIMTestResultView,
    DashboardPluginCatalogView,
    DashboardPluginConfigView,
    DashboardPluginDependencyView,
    DashboardPluginDetailView,
    DashboardPluginOptionsCatalogView,
    DashboardPluginPackageExport,
    DashboardPluginPortListView,
    IMSetupRequest,
    PluginAdmissionReceipt,
    PluginAssetContent,
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalCandidatesView,
    PluginExternalContentsView,
    PluginExternalImportResponse,
    PluginExternalSource,
    PluginFamilyRemovalResultView,
    PluginRemovalResultView,
    ToolDirectoryCatalogView,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.resolution import ResolvedContext
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CapabilityToken,
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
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

    async def authenticate_bridge_asset(
        self,
        *,
        plugin_name: str,
        asset_token: CapabilityToken,
    ) -> Result[BoundaryAuthorization, BoundaryError]:
        return await dashboard.authenticate_bridge_asset(
            self, plugin_name=plugin_name, asset_token=asset_token
        )

    def exact_pinned_package(
        self,
        runtime: PluginCatalogRuntime,
        binding: PluginBinding,
    ) -> PortablePluginPackage:
        return skills.exact_pinned_package(self, runtime, binding)

    def effective_skills(
        self,
        runtime: PluginCatalogRuntime,
        *,
        configuration: ResolvedContext,
    ) -> tuple[EffectiveSkillPackage, ...]:
        "Read Skill declarations from the exact resolved package pins."

        return skills.effective_skills(self, runtime, configuration=configuration)

    async def reconcile_builtin_bindings(self, runtime: PluginCatalogRuntime) -> None:
        "Converge every Built-in Instance binding before Job admission resumes."

        return await activation.reconcile_builtin_bindings(self, runtime)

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

    async def dashboard_im_connections(
        self,
        context: BoundaryCallContext,
        runtime: PluginCatalogRuntime,
    ) -> Result[tuple[DashboardIMConnectionView, ...], BoundaryError]:
        return await gateway.dashboard_im_connections(self, context, runtime)

    async def dashboard_im_presence(
        self, context: BoundaryCallContext
    ) -> Result[tuple[DashboardIMPresenceView, ...], BoundaryError]:
        return await gateway.dashboard_im_presence(self, context)

    async def dashboard_activate(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        *,
        name: str,
        version: str,
    ) -> Result[PluginActivationResult, BoundaryError]:
        return await activation.dashboard_activate(
            self, context, runtime, name=name, version=version
        )

    async def dashboard_deactivate(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        *,
        name: str,
    ) -> Result[PluginDeactivationResult, BoundaryError]:
        return await activation.dashboard_deactivate(self, context, runtime, name=name)

    async def dashboard_remove(
        self,
        context: MutationCallContext,
        runtime: PluginLibraryRuntime,
        *,
        name: str,
        version: str,
    ) -> Result[PluginRemovalResultView, BoundaryError]:
        return await library.dashboard_remove(
            self, context, runtime, name=name, version=version
        )

    async def dashboard_remove_family(
        self,
        context: MutationCallContext,
        runtime: PluginLibraryRuntime,
        *,
        name: str,
    ) -> Result[PluginFamilyRemovalResultView, BoundaryError]:
        "Delete every installed version of a family, atomically.\n\n        The family is removed only when every one of its versions is individually\n        removable under the single removal authority (`_removal_refusal`). If any\n        version is blocked, nothing is removed and the refusal enumerates every\n        blocked version with its per-version reason.\n"

        return await library.dashboard_remove_family(self, context, runtime, name=name)

    async def dashboard_export_package(
        self,
        context: BoundaryCallContext,
        runtime: PluginLibraryRuntime,
        *,
        name: str,
        version: str,
    ) -> Result[DashboardPluginPackageExport, BoundaryError]:
        "Render one exact Catalog package as its canonical transport archive."

        return await library.dashboard_export_package(
            self, context, runtime, name=name, version=version
        )

    async def dashboard_admit_package(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        *,
        content: bytes,
    ) -> Result[PluginAdmissionReceipt, BoundaryError]:
        "Admit one operator-supplied package to the Instance Catalog.\n\n        Identity is read out of the package: the request asserts nothing about\n        name, version or digest, so there is nothing for it to disagree about.\n"

        return await library.dashboard_admit_package(
            self, context, runtime, content=content
        )

    async def dashboard_external_candidates(
        self,
        context: BoundaryCallContext,
        runtime: PluginCatalogRuntime,
        *,
        query: str | None = None,
        source: PluginExternalSource | None = None,
        kind: PluginExternalCandidateKind | None = None,
        partial: bool = False,
    ) -> Result[PluginExternalCandidatesView, BoundaryError]:
        return await external.dashboard_external_candidates(
            self,
            context,
            runtime,
            query=query,
            source=source,
            kind=kind,
            partial=partial,
        )

    async def dashboard_inspect_external_plugin(
        self,
        context: BoundaryCallContext,
        *,
        candidate_id: PluginExternalCandidateId,
    ) -> Result[PluginExternalContentsView, BoundaryError]:
        return await external.dashboard_inspect_external_plugin(
            self, context, candidate_id=candidate_id
        )

    async def dashboard_import_external_plugins(
        self,
        context: MutationCallContext,
        runtime: PluginCatalogRuntime,
        *,
        candidate_ids: tuple[PluginExternalCandidateId, ...],
    ) -> Result[PluginExternalImportResponse, BoundaryError]:
        return await external.dashboard_import_external_plugins(
            self, context, runtime, candidate_ids=candidate_ids
        )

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
            return self.plugin_detail(name, version, runtime=runtime)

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
            return self._dependency_installation.view(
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
            return self._dependency_installation.start(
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

    async def dashboard_im_contract(
        self,
        context: BoundaryCallContext,
        plugin_name: str,
    ) -> Result[IMSetupContract, BoundaryError]:
        return await gateway.dashboard_im_contract(self, context, plugin_name)

    async def dashboard_start_im_session(
        self,
        context: MutationCallContext,
        plugin_name: str,
        request: IMSetupSessionStartRequest,
    ) -> Result[DashboardIMSetupSessionStatusView, BoundaryError]:
        return await gateway.dashboard_start_im_session(
            self, context, plugin_name, request
        )

    async def dashboard_im_session(
        self,
        context: BoundaryCallContext,
        plugin_name: str,
        session_id: str,
    ) -> Result[DashboardIMSetupSessionStatusView, BoundaryError]:
        return await gateway.dashboard_im_session(
            self, context, plugin_name, session_id
        )

    async def dashboard_refresh_im_session(
        self,
        context: MutationCallContext,
        plugin_name: str,
        session_id: str,
    ) -> Result[DashboardIMSetupSessionStatusView, BoundaryError]:
        return await gateway.dashboard_refresh_im_session(
            self, context, plugin_name, session_id
        )

    async def dashboard_watch_im_session(
        self,
        context: BoundaryCallContext,
        plugin_name: str,
        session_id: str,
    ) -> Result[AsyncIterator[DashboardIMSetupSessionStatusView], BoundaryError]:
        return await gateway.dashboard_watch_im_session(
            self, context, plugin_name, session_id
        )

    async def dashboard_test_im(
        self,
        context: MutationCallContext,
        plugin_name: str,
        request: IMSetupRequest,
    ) -> Result[DashboardIMTestResultView, BoundaryError]:
        return await gateway.dashboard_test_im(self, context, plugin_name, request)

    async def bridge_asset(
        self,
        context: BoundaryCallContext,
        plugin_name: str,
        asset_token: CapabilityToken,
        file_path: str,
    ) -> Result[PluginAssetContent, BoundaryError]:
        return await dashboard.bridge_asset(
            self, context, plugin_name, asset_token, file_path
        )

    async def agent_list(self, runtime: PluginLibraryRuntime) -> JsonObject:
        return await catalog_view.agent_list(self, runtime)

    async def agent_search_external(
        self,
        runtime: PluginCatalogRuntime,
        *,
        query: str | None,
        source: PluginExternalSource | None,
    ) -> JsonObject:
        return await external.agent_search_external(
            self, runtime, query=query, source=source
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

    async def agent_prepare_remote_install(
        self,
        *,
        candidate_id: PluginExternalCandidateId,
    ) -> JsonObject:
        return await external.agent_prepare_remote_install(
            self, candidate_id=candidate_id
        )

    async def capture_external_plugin_package(
        self,
        *,
        candidate_id: PluginExternalCandidateId,
    ) -> external.CapturedExternalPluginPackage:
        return await external.capture_external_plugin_package(
            self, candidate_id=candidate_id
        )

    async def agent_install_remote_prepared(
        self,
        runtime: PluginCatalogRuntime,
        *,
        context_id: ContextId,
        package: external.CapturedExternalPluginPackage,
        idempotency_key: IdempotencyKey,
    ) -> JsonObject:
        return await external.agent_install_remote_prepared(
            self,
            runtime,
            context_id=context_id,
            package=package,
            idempotency_key=idempotency_key,
        )

    async def agent_install_remote(
        self,
        runtime: PluginCatalogRuntime,
        *,
        context_id: ContextId,
        candidate_id: PluginExternalCandidateId,
        expected_name: PluginName,
        expected_version: PluginVersion,
        expected_content_digest: PluginContentDigest,
        idempotency_key: IdempotencyKey,
    ) -> JsonObject:
        return await external.agent_install_remote(
            self,
            runtime,
            context_id=context_id,
            candidate_id=candidate_id,
            expected_name=expected_name,
            expected_version=expected_version,
            expected_content_digest=expected_content_digest,
            idempotency_key=idempotency_key,
        )

    async def catalog(
        self, runtime: PluginLibraryRuntime
    ) -> DashboardPluginCatalogView:
        return await catalog_view.catalog(self, runtime)

    def agent_checkout(
        self,
        runtime: PluginCatalogRuntime,
        *,
        filesystem_projection: ContextFilesystemProjection,
        name: PluginName,
        version: PluginVersion,
    ) -> JsonObject:
        return library.agent_checkout(
            self,
            runtime,
            filesystem_projection=filesystem_projection,
            name=name,
            version=version,
        )

    async def prepare_agent_plugin_authoring(
        self,
        runtime: PluginCatalogRuntime,
        *,
        operation: PluginOperation,
        request: PluginExactPackageRequest | PluginPathRequest,
        role: AgentRole,
        filesystem_projection: ContextFilesystemProjection,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        return await library.prepare_agent_authoring(
            self,
            runtime,
            operation=operation,
            request=request,
            role=role,
            filesystem_projection=filesystem_projection,
            ctx=ctx,
        )

    def agent_new(
        self,
        runtime: PluginCatalogRuntime,
        *,
        filesystem_projection: ContextFilesystemProjection,
        name: PluginName,
        version: PluginVersion,
    ) -> JsonObject:
        return library.agent_new(
            self,
            runtime,
            filesystem_projection=filesystem_projection,
            name=name,
            version=version,
        )

    def agent_pack(
        self,
        *,
        filesystem_projection: ContextFilesystemProjection,
        path: str,
    ) -> JsonObject:
        return library.agent_pack(
            self, filesystem_projection=filesystem_projection, path=path
        )

    def agent_prepare_install(
        self,
        *,
        filesystem_projection: ContextFilesystemProjection,
        path: str,
    ) -> JsonObject:
        return library.agent_prepare_install(
            self, filesystem_projection=filesystem_projection, path=path
        )

    async def capture_agent_plugin_source(
        self, *, ctx: StepKernelCtx, path: str, draft_only: bool = False
    ) -> CapturedPluginSource:
        return await self._package_archive.capture_agent_source(
            ctx=ctx, path=path, draft_only=draft_only
        )

    async def agent_install_captured(
        self,
        runtime: PluginCatalogRuntime,
        *,
        package: PortablePluginPackage,
        context_id: ContextId,
        expected_name: PluginName,
        expected_version: PluginVersion,
        expected_content_digest: PluginContentDigest,
        expected_facts: PluginInstallFacts,
        idempotency_key: IdempotencyKey,
    ) -> JsonObject:
        return await library.agent_install_captured(
            self,
            runtime,
            package=package,
            context_id=context_id,
            expected_name=expected_name,
            expected_version=expected_version,
            expected_content_digest=expected_content_digest,
            expected_facts=expected_facts,
            idempotency_key=idempotency_key,
        )

    async def agent_install(
        self,
        runtime: PluginCatalogRuntime,
        *,
        filesystem_projection: ContextFilesystemProjection,
        context_id: ContextId,
        path: str,
        expected_name: PluginName,
        expected_version: PluginVersion,
        expected_content_digest: PluginContentDigest,
        expected_facts: PluginInstallFacts,
        idempotency_key: IdempotencyKey,
    ) -> JsonObject:
        return await library.agent_install(
            self,
            runtime,
            filesystem_projection=filesystem_projection,
            context_id=context_id,
            path=path,
            expected_name=expected_name,
            expected_version=expected_version,
            expected_content_digest=expected_content_digest,
            expected_facts=expected_facts,
            idempotency_key=idempotency_key,
        )

    async def admit_declared_package(
        self,
        runtime: PluginCatalogRuntime,
        *,
        source: Path,
        context_id: ContextId,
        idempotency_key: IdempotencyKey,
    ) -> PluginAdmissionReceipt:
        "Admit one run-declared Plugin package at run start.\n\n        ``source`` is a host-absolute package source: either a package source\n        directory or a canonical ZIP. The package archive authority already\n        normalizes either shape into the same canonical package, so both are\n        accepted here. The caller is run start, where no agent is acting, so\n        this files no access request and requires no Tool permission: admission\n        authority follows the package's origin. The package\n        records the acting Job as historical admission provenance. Catalog\n        visibility is shared after admission; binding it into ``job_id`` is\n        Phase 4's `agent_activate` call, not this method's concern.\n"

        return await library.admit_declared_package(
            self,
            runtime,
            source=source,
            context_id=context_id,
            idempotency_key=idempotency_key,
        )

    def prepare_plugin_removal(
        self,
        runtime: PluginLibraryRuntime,
        *,
        name: PluginName,
        version: PluginVersion,
    ) -> library.PreparedPluginRemoval:
        return library.prepare_plugin_removal(self, runtime, name=name, version=version)

    async def agent_remove_prepared(
        self,
        runtime: PluginLibraryRuntime,
        *,
        target: library.PreparedPluginRemoval,
        idempotency_key: IdempotencyKey,
    ) -> JsonObject:
        return await library.agent_remove_prepared(
            self, runtime, target=target, idempotency_key=idempotency_key
        )

    async def agent_remove(
        self,
        runtime: PluginLibraryRuntime,
        *,
        name: PluginName,
        version: PluginVersion,
        idempotency_key: IdempotencyKey,
    ) -> JsonObject:
        return await library.agent_remove(
            self, runtime, name=name, version=version, idempotency_key=idempotency_key
        )

    def catalog_packages(
        self, runtime: PluginCatalogRuntime
    ) -> tuple[ResolvedCatalogPackage, ...]:
        return catalog_family.catalog_packages(self, runtime)

    def require_catalog_package(
        self,
        runtime: PluginCatalogRuntime,
        name: PluginName,
        version: PluginVersion,
    ) -> ResolvedCatalogPackage:
        return catalog_family.require_catalog_package(self, runtime, name, version)

    def require_satisfied_dependencies(
        self,
        catalog: tuple[ResolvedCatalogPackage, ...],
        manifest: PluginManifest,
        *,
        operation: str,
    ) -> None:
        return catalog_family.require_satisfied_dependencies(
            self, catalog, manifest, operation=operation
        )

    def options(self) -> DashboardPluginOptionsCatalogView:
        return dashboard.options(self)

    def tool_directory(self) -> ToolDirectoryCatalogView:
        "Every registered Tool, as the permission-selectable forest.\n\n        Reuses ``PluginRegistry.visible_tool_specs`` -- the authoritative\n        Tool-visibility source the sandbox link map and the Tool docs\n        snapshot already derive from -- with no exclusions, so this always\n        reflects everything an operator could grant.\n"

        return dashboard.tool_directory(self)

    async def config_view(
        self,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
        plugin_version: str,
    ) -> DashboardPluginConfigView:
        return await configuration.config_view(
            self, runtime, plugin_name, plugin_version
        )

    def ports(self, plugin_name: str) -> DashboardPluginPortListView:
        return dashboard.ports(self, plugin_name)

    def plugin_detail(
        self,
        name: str,
        version: str,
        *,
        runtime: PluginCatalogRuntime | None = None,
    ) -> DashboardPluginDetailView:
        return dashboard.plugin_detail(self, name, version, runtime=runtime)

    async def dashboard_plugin_asset(
        self,
        context: BoundaryCallContext,
        name: str,
        version: str,
        path: str,
    ) -> Result[PluginAssetContent, BoundaryError]:
        return await dashboard.dashboard_plugin_asset(
            self, context, name, version, path
        )

    async def write_instance_config(
        self,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
        plugin_version: str,
        values: dict[str, object],
        idempotency_key: IdempotencyKey,
        *,
        authenticated_profile: VerifiedMessagingProfile | None = None,
    ) -> DashboardPluginConfigView:
        return await configuration.write_instance_config(
            self,
            runtime,
            plugin_name,
            plugin_version,
            values,
            idempotency_key,
            authenticated_profile=authenticated_profile,
        )

    def read_instance_config(
        self,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
    ) -> dict[str, object]:
        "Read one instance Plugin config through the existing config authority."

        return configuration.read_instance_config(self, runtime, plugin_name)

    async def activate_instance(
        self,
        runtime: PluginCatalogRuntime,
        *,
        name: PluginName,
        version: PluginVersion,
        idempotency_key: IdempotencyKey,
    ) -> None:
        return await activation.activate_instance(
            self, runtime, name=name, version=version, idempotency_key=idempotency_key
        )

    async def deactivate_instance(
        self,
        runtime: PluginCatalogRuntime,
        *,
        name: PluginName,
        idempotency_key: IdempotencyKey,
    ) -> PluginDeactivationResult:
        return await activation.deactivate_instance(
            self, runtime, name=name, idempotency_key=idempotency_key
        )

    def im_connections(
        self, runtime: PluginCatalogRuntime
    ) -> tuple[DashboardIMConnectionView, ...]:
        return gateway.im_connections(self, runtime)

    @staticmethod
    def gateway_connection_view(
        runtime: PluginCatalogRuntime, profile: IMProfileSnapshot
    ) -> DashboardIMConnectionView:
        return gateway.gateway_connection_view(runtime, profile)

    def im_contract(self, plugin_name: str):
        return gateway.im_contract(self, plugin_name)
