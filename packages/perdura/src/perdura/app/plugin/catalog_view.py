"""Plugin catalog view application authority."""

from __future__ import annotations

from typing import TYPE_CHECKING

from packaging.version import Version
from perdura.abi.json import JsonObject
from perdura.abi.plugin.catalog import (
    PluginArtifactLocation,
    PluginLibraryView,
)
from perdura.app.plugin.catalog import (
    PluginLibraryRuntime,
    _binding_projection,
    _components,
    _supported_surfaces,
    read_catalog,
)
from perdura.app.plugin.command_keys import _json_object
from perdura.app.plugin.disable_policy import package_is_core
from perdura.app.plugin.library import _package_removable
from perdura.contracts.dashboard.plugins import (
    DashboardPluginCatalogFamilyView,
    DashboardPluginCatalogVersionView,
    DashboardPluginCatalogView,
    PluginBindingsView,
)
from perdura.primitive.identities import PluginName

if TYPE_CHECKING:
    from perdura.app.plugin.use_cases import PluginUseCases


async def agent_list(self: PluginUseCases, runtime: PluginLibraryRuntime) -> JsonObject:
    catalog = await self.catalog(runtime)
    # Agents read the portable description; the per-language display text is
    # the Dashboard's (PLUGIN-DISPLAY-TEXT-001).
    library = PluginLibraryView.model_validate(
        catalog.model_dump(
            include={"packages"},
            exclude={
                "packages": {
                    "__all__": {"versions": {"__all__": {"display_description"}}}
                }
            },
        )
    )
    return _json_object(library.model_dump(mode="json"))


async def catalog(
    self: PluginUseCases, runtime: PluginLibraryRuntime
) -> DashboardPluginCatalogView:
    reading = read_catalog(self, runtime)
    catalog = reading.packages
    refused = runtime.state.plugins.refused_packages
    views: list[DashboardPluginCatalogVersionView] = []
    names_by_view: list[PluginName] = []
    for package in catalog:
        views.append(
            DashboardPluginCatalogVersionView(
                version=package.version,
                description=package.manifest.description,
                display_description=package.manifest.display_description,
                artifact_location=package.artifact_location,
                content_digest=package.content_digest,
                components=_components(self, package),
                surfaces=_supported_surfaces(self, package),
                core=package_is_core(package),
                removable=await _package_removable(
                    self, runtime, catalog, package.name, package.version
                ),
            )
        )
        names_by_view.append(package.name)
    for stored in refused:
        description = (
            stored.manifest.get("description")
            if isinstance(stored.manifest, dict)
            else None
        )
        views.append(
            DashboardPluginCatalogVersionView(
                version=stored.version,
                description=description if isinstance(description, str) else "",
                display_description=(
                    description if isinstance(description, str) else ""
                ),
                artifact_location=PluginArtifactLocation.CATALOG,
                content_digest=stored.content_digest,
                surfaces=(),
                removable=await _package_removable(
                    self, runtime, catalog, stored.name, stored.version
                ),
                refusal=stored.refusal,
            )
        )
        names_by_view.append(stored.name)
    for unreadable in reading.unreadable:
        lost = unreadable.package
        views.append(
            DashboardPluginCatalogVersionView(
                version=lost.version,
                description=lost.manifest.description,
                display_description=lost.manifest.display_description,
                artifact_location=PluginArtifactLocation.CATALOG,
                content_digest=lost.content_digest,
                surfaces=(),
                removable=await _package_removable(
                    self, runtime, catalog, lost.name, lost.version
                ),
                refusal=unreadable.cause,
            )
        )
        names_by_view.append(lost.name)
    packages: list[DashboardPluginCatalogFamilyView] = []
    for name in sorted(frozenset(names_by_view)):
        versions = tuple(
            sorted(
                (
                    view
                    for view, view_name in zip(views, names_by_view, strict=True)
                    if view_name == name
                ),
                key=lambda view: Version(str(view.version)),
                reverse=True,
            )
        )
        packages.append(
            DashboardPluginCatalogFamilyView(
                name=name, latest_version=versions[0].version, versions=versions
            )
        )
    instance_bindings = tuple(
        _binding_projection(
            self,
            runtime,
            binding,
            activation=runtime.state.plugins.activation(binding.name),
            target=runtime.state.plugins.activation_target(binding.name),
            configured=runtime.state.plugins.config_for(binding.name) is not None,
            config_refusal=(
                None
                if (
                    refused := runtime.state.plugins.refused_configuration(binding.name)
                )
                is None
                else refused.refusal
            ),
            catalog=reading,
        )
        for binding in runtime.state.plugins.bindings
    )
    return DashboardPluginCatalogView(
        packages=tuple(packages),
        bindings=PluginBindingsView(instance=instance_bindings),
    )
