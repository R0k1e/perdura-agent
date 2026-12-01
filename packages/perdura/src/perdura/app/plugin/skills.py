"""Plugin skills application authority."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.skill_declaration import PluginSkillDeclaration
from perdura.app.plugin.catalog import PluginCatalogRuntime, require_catalog_package_in
from perdura.app.plugin.package import PortablePluginPackage
from perdura.kernel.context.resolution import ResolvedContext
from perdura.primitive.identities import PluginContentDigest, PluginName, PluginVersion
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from perdura.app.plugin.use_cases import PluginUseCases


class EffectiveSkillPackage(BaseModel):
    """Application projection of one effective package-owned Skill."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    declaration: PluginSkillDeclaration
    plugin_name: PluginName
    plugin_version: PluginVersion
    content_digest: PluginContentDigest
    content: bytes
    origin: ContextRevision


def exact_pinned_package(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    binding: PluginBinding,
) -> PortablePluginPackage:
    package = self.require_catalog_package(runtime, binding.name, binding.version)
    if package.content_digest != binding.content_digest:
        raise ValueError("Pinned Plugin bytes do not match the exact Catalog package")
    return package


def effective_skills(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    configuration: ResolvedContext,
) -> tuple[EffectiveSkillPackage, ...]:
    """Read Skill declarations from the exact resolved package pins."""
    catalog = self.catalog_packages(runtime)
    effective: list[EffectiveSkillPackage] = []
    for selection in configuration.plugins:
        binding = selection.binding
        if binding is None:
            continue
        package = require_catalog_package_in(catalog, binding.name, binding.version)
        if binding.content_digest != package.content_digest:
            raise ValueError("Resolved Skill package digest does not match Catalog")
        declarations = self._package_archive.discover_skills(package)
        effective.extend(
            EffectiveSkillPackage(
                declaration=declaration,
                plugin_name=package.name,
                plugin_version=package.version,
                content_digest=package.content_digest,
                content=package.content,
                origin=selection.origin,
            )
            for declaration in declarations
        )
    names = tuple(item.declaration.name for item in effective)
    if len(names) != len(frozenset(names)):
        raise ValueError(
            "Effective Plugin bindings expose duplicate Skill names; "
            f"lineage={configuration.lineage!r} names={names!r}"
        )
    return tuple(sorted(effective, key=lambda item: item.declaration.name))
