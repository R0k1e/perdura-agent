"""Plugin dashboard application authority."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.plugin.browser import BrowserBackend
from perdura.abi.plugin.data_plane import DataPlanePathsSource
from perdura.abi.plugin.data_plane_binding import (
    DataPlaneContentSource,
    DataPlaneSurfaceBinding,
)
from perdura.abi.plugin.filesystem import PluginFilesystemPlaneSpec
from perdura.abi.plugin.port import PluginPort
from perdura.abi.plugin.provider import ProviderCapability, ProviderSpec
from perdura.abi.plugin.runtime_settings import qualified_mcp_connect_id
from perdura.abi.tool.directory import build_tool_directory_tree
from perdura.app.application_boundary import (
    BoundaryAuthorization,
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    ForbiddenBoundaryError,
    NotFoundBoundaryError,
    boundary_result,
)
from perdura.app.config.experiment import USER_CONFIGURABLE_WEB_SEARCH_PROVIDERS
from perdura.app.plugin.catalog import (
    PluginCatalogRuntime,
    ResolvedCatalogPackage,
    _catalog_package,
    _components,
    _require_package,
)
from perdura.app.plugin.package import PluginPackageMember
from perdura.app.plugin_host.hooks import OwnedHookBinding
from perdura.app.plugin_host.registry_contracts import (
    PluginNotFoundError,
    PluginPackageRegistration,
)
from perdura.contracts.dashboard.plugins import (
    DashboardPluginDataPlaneContributionView,
    DashboardPluginDataPlanePathView,
    DashboardPluginDataPlaneView,
    DashboardPluginDetailView,
    DashboardPluginFileEntryView,
    DashboardPluginFilesystemPlaneDetailView,
    DashboardPluginHookView,
    DashboardPluginMcpServerView,
    DashboardPluginMemoryView,
    DashboardPluginMessageGuideView,
    DashboardPluginOptionsCatalogView,
    DashboardPluginPortListView,
    DashboardPluginPortView,
    DashboardPluginProviderCapabilityView,
    DashboardPluginProviderView,
    DashboardPluginSkillDetailView,
    PluginAssetContent,
    ToolDirectoryCatalogView,
)
from perdura.kernel.messaging.presentation_registry import (
    RegisteredMessageGuideContribution,
)
from perdura.primitive.identities import (
    CapabilityToken,
    PluginName,
    PluginVersion,
    PrincipalId,
)
from returns.result import Failure, Result, Success

if TYPE_CHECKING:
    from perdura.app.plugin.use_cases import PluginUseCases


def _dashboard_plugin_port_view(port: PluginPort) -> DashboardPluginPortView:
    return DashboardPluginPortView(
        name=port.name,
        input_schema_ref=port.input_schema_ref,
        output_schema_ref=port.output_schema_ref,
        auth_mode=port.auth_mode,
        scope=port.scope,
        activation_policy=port.activation_policy,
        description=port.description,
        im_ingress_mechanisms=port.im_ingress_mechanisms,
        im_inbound_supported=port.im_inbound_supported,
        im_outbound_supported=port.im_outbound_supported,
        im_attachment_supported=port.im_attachment_supported,
        im_reply_addressable=port.im_reply_addressable,
    )


def _dashboard_plugin_hook_view(binding: OwnedHookBinding) -> DashboardPluginHookView:
    return DashboardPluginHookView(
        phase=binding.phase,
        hook_name=binding.hook_name,
        tool_names=tuple(sorted(binding.tool_names)),
    )


def _dashboard_plugin_message_guide_view(
    contribution: RegisteredMessageGuideContribution,
) -> DashboardPluginMessageGuideView:
    return DashboardPluginMessageGuideView(
        target=contribution.contribution.target,
        contributor_id=contribution.contribution.contributor_id,
        injection_rule=contribution.contribution.injection_rule,
    )


def _dashboard_plugin_data_plane_paths(
    source: DataPlaneContentSource,
) -> tuple[DashboardPluginDataPlanePathView, ...]:
    """Only a paths source names locations before a Step assembles.

    A provider declares none: its content exists only once the host invokes it
    for one Job and Task.
    """

    if not isinstance(source, DataPlanePathsSource):
        return ()
    return tuple(
        DashboardPluginDataPlanePathView(
            root=path.root.value,
            relative_path=path.relative_path,
        )
        for path in source.paths
    )


def _dashboard_plugin_data_plane_contribution_view(
    declaration: DataPlaneSurfaceBinding,
) -> DashboardPluginDataPlaneContributionView:
    return DashboardPluginDataPlaneContributionView(
        section_kind=str(declaration.section_kind),
        title=declaration.title,
        source_kind=declaration.source.kind.value,
        paths=_dashboard_plugin_data_plane_paths(declaration.source),
    )


def _dashboard_plugin_provider_capability_view(
    capability: ProviderCapability,
) -> DashboardPluginProviderCapabilityView:
    return DashboardPluginProviderCapabilityView(
        provider_name=capability.provider_name,
        credential_mode=capability.credential_mode,
        auth_label=capability.auth_label,
        auth_copy=capability.auth_copy,
        requires_api_key=capability.requires_api_key,
        accepts_auth_file=capability.accepts_auth_file,
        account_usage_access_mode=capability.account_usage_access_mode,
        login_hint=capability.login_hint,
        quick_setup_hint=capability.quick_setup_hint,
        media_capabilities=capability.media_capabilities,
        supports_prompt_cache=capability.supports_prompt_cache,
        debug_request_path=capability.debug_request_path,
        debug_default_base_url=capability.debug_default_base_url,
        supports_server_side_search=capability.supports_server_side_search,
        provides_model_listing=capability.provides_model_listing,
        provides_auth_status=capability.provides_auth_status,
    )


def _dashboard_plugin_provider_view(spec: ProviderSpec) -> DashboardPluginProviderView:
    return DashboardPluginProviderView(
        name=spec.name,
        provider_names=spec.provider_names,
        catalog_provider_names=spec.catalog_provider_names,
        capabilities=tuple(
            _dashboard_plugin_provider_capability_view(capability)
            for capability in spec.capabilities
        ),
        description=spec.description,
        tokenizer_label=spec.tokenizer_label,
    )


def _skill_directory_prefix(entrypoint: str) -> str:
    """The package-relative directory holding a Skill, or "" at the package root."""

    separator_index = entrypoint.rfind("/")
    if separator_index < 0:
        return ""
    return entrypoint[: separator_index + 1]


def _dashboard_plugin_members_under(
    members: tuple[PluginPackageMember, ...], prefix: str
) -> tuple[DashboardPluginFileEntryView, ...]:
    """Project the members under one package-relative prefix.

    Membership is not recomputed here. Walking the tree a second time is what let
    interpreter build products into this listing while the exported package never
    contained them.
    """

    return tuple(
        DashboardPluginFileEntryView(path=member.path, size=member.size)
        for member in members
        if member.path.startswith(prefix)
    )


def _dashboard_plugin_skill_files(
    members: tuple[PluginPackageMember, ...], entrypoint: str
) -> tuple[DashboardPluginFileEntryView, ...]:
    return _dashboard_plugin_members_under(members, _skill_directory_prefix(entrypoint))


def _dashboard_plugin_filesystem_plane_view(
    members: tuple[PluginPackageMember, ...], declaration: PluginFilesystemPlaneSpec
) -> DashboardPluginFilesystemPlaneDetailView:
    return DashboardPluginFilesystemPlaneDetailView(
        declaration=declaration,
        files=_dashboard_plugin_members_under(
            members, f"{declaration.package_relative_source}/"
        ),
    )


async def authenticate_bridge_asset(
    self: PluginUseCases,
    *,
    plugin_name: str,
    asset_token: CapabilityToken,
) -> Result[BoundaryAuthorization, BoundaryError]:
    if not self._asset_grants.verify(
        plugin_name=plugin_name,
        token=asset_token,
    ):
        return Failure(
            ForbiddenBoundaryError(
                problem=BoundaryProblem(message="Plugin asset capability is invalid.")
            )
        )
    return Success(
        BoundaryAuthorization(
            principal_id=PrincipalId(f"plugin-asset:{plugin_name}"),
            capabilities=frozenset({asset_token}),
        )
    )


async def bridge_asset(
    self: PluginUseCases,
    context: BoundaryCallContext,
    plugin_name: str,
    asset_token: CapabilityToken,
    file_path: str,
) -> Result[PluginAssetContent, BoundaryError]:
    if (
        context.principal_id != PrincipalId(f"plugin-asset:{plugin_name}")
        or asset_token not in context.capabilities
        or not self._asset_grants.verify(
            plugin_name=plugin_name,
            token=asset_token,
        )
    ):
        return Failure(
            ForbiddenBoundaryError(
                problem=BoundaryProblem(
                    message="Plugin asset context does not match capability."
                )
            )
        )

    async def resolve_package() -> PluginPackageRegistration:
        return _require_package(self, plugin_name)

    package_result = await boundary_result(resolve_package)
    if isinstance(package_result, Failure):
        return Failure(package_result.failure())
    package = package_result.unwrap()
    return self._package_archive.read_dashboard_asset(
        root=package.root,
        file_path=file_path,
    )


def options(self: PluginUseCases) -> DashboardPluginOptionsCatalogView:
    return DashboardPluginOptionsCatalogView(
        web_search_providers=tuple(
            provider.value for provider in USER_CONFIGURABLE_WEB_SEARCH_PROVIDERS
        ),
        browser_backends=tuple(item.value for item in BrowserBackend),
    )


def tool_directory(self: PluginUseCases) -> ToolDirectoryCatalogView:
    """Project the registry's visible Tool specs into the catalog tree.

    The same visible specs supply sandbox links and Tool documentation;
    permission rules are evaluated against actual prepared objects separately.
    """
    return ToolDirectoryCatalogView(
        root=build_tool_directory_tree(self._registry.visible_tool_specs())
    )


def ports(self: PluginUseCases, plugin_name: str) -> DashboardPluginPortListView:
    _require_package(self, plugin_name)
    ports = self._registry.list_plugin_ports_for_owner(plugin_name)
    return DashboardPluginPortListView(
        plugin_name=PluginName(plugin_name),
        ports=tuple(_dashboard_plugin_port_view(port) for port in ports),
    )


def exact_package(
    self: PluginUseCases,
    name: str,
    version: str,
    *,
    runtime: PluginCatalogRuntime | None,
) -> PluginPackageRegistration | ResolvedCatalogPackage:
    """The package this name and version mean, registered or only catalogued."""

    package = self._registry.plugin_package(name, version)
    if package is not None:
        return package
    catalogued = (
        None
        if runtime is None
        else _catalog_package(self, runtime, PluginName(name), PluginVersion(version))
    )
    if catalogued is None:
        raise PluginNotFoundError(f"Plugin {name!r} version {version!r} not found")
    return catalogued


def plugin_detail(
    self: PluginUseCases,
    name: str,
    version: str,
    *,
    runtime: PluginCatalogRuntime | None = None,
) -> DashboardPluginDetailView:
    registration = self._registry.plugin_package(name, version)
    package = exact_package(self, name, version, runtime=runtime)
    manifest = package.manifest
    memory_provider = self._registry.memory_providers.get(name)
    # Read membership once per response: every Skill and every filesystem
    # plane projects out of the same member list rather than each one walking
    # the package tree again.
    try:
        skills = self._package_archive.discover_skills(package)
    except ValueError:
        skills = ()
    try:
        mcp_servers = self._package_archive.discover_mcp_servers(package)
    except ValueError:
        mcp_servers = ()
    members = (
        self._package_archive.list_members(root=registration.root)
        if registration is not None and (skills or manifest.filesystem)
        else ()
    )
    return DashboardPluginDetailView(
        name=PluginName(name),
        version=PluginVersion(version),
        components=_components(self, package),
        filesystem=tuple(
            _dashboard_plugin_filesystem_plane_view(members, declaration)
            for declaration in manifest.filesystem
        ),
        message_definitions=(
            () if registration is None else registration.message_definitions
        ),
        python_dependencies=manifest.python_dependencies,
        plugin_dependencies=manifest.plugin_dependencies,
        ui=manifest.ui,
        skills=tuple(
            DashboardPluginSkillDetailView(
                declaration=skill,
                files=_dashboard_plugin_skill_files(members, skill.entrypoint),
            )
            for skill in skills
        ),
        hooks=tuple(
            _dashboard_plugin_hook_view(binding)
            for binding in self._registry.list_plugin_hooks_for_owner(name)
        ),
        tools=self._registry.list_plugin_tools_for_owner(name),
        handles=self._registry.list_plugin_handles_for_owner(name),
        message_guides=tuple(
            _dashboard_plugin_message_guide_view(contribution)
            for contribution in self._registry.message_guide_registry.registrations()
            if contribution.owner == name
        ),
        providers=tuple(
            _dashboard_plugin_provider_view(spec)
            for spec in self._registry.list_plugin_providers_for_owner(name)
        ),
        data_plane=DashboardPluginDataPlaneView(
            contributions=tuple(
                _dashboard_plugin_data_plane_contribution_view(owned.declaration)
                for owned in self._registry.list_data_plane_surface_declarations(
                    owners={name}
                )
            ),
        ),
        memory=(
            None
            if memory_provider is None
            else DashboardPluginMemoryView(
                provider_name=memory_provider.name,
                injection_rule=memory_provider.injection_rule,
            )
        ),
        mcp_servers=tuple(
            DashboardPluginMcpServerView(
                connect_id=str(qualified_mcp_connect_id(name, server.key)),
                key=server.key,
                transport=server.transport,
                url=server.url,
                description=server.description,
            )
            for server in mcp_servers
        ),
    )


async def dashboard_plugin_asset(
    self: PluginUseCases,
    context: BoundaryCallContext,
    name: str,
    version: str,
    path: str,
) -> Result[PluginAssetContent, BoundaryError]:
    del context
    registration = self._registry.plugin_package(name, version)
    if registration is None:
        return Failure(
            NotFoundBoundaryError(
                problem=BoundaryProblem(message="Plugin package not found")
            )
        )
    return self._package_archive.read_package_asset(
        root=registration.root, file_path=path
    )
