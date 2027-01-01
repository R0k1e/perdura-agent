"""Which plugins may be disabled or deactivated, and the refusal when not."""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.plugin.catalog import PluginArtifactLocation
from perdura.app.plugin.catalog import ResolvedCatalogPackage
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.kernel.plugin_disable import (
    PluginDisableRefusalReason,
    PluginDisableRefused,
)
from perdura.primitive.identities import PluginName, PluginVersion


def package_is_core(package: ResolvedCatalogPackage) -> bool:
    """Whether a Builtin is in the core set or declares itself core."""

    return package.artifact_location is PluginArtifactLocation.BUILTIN and (
        package.name in CORE_PLUGINS or package.manifest.core
    )


def enabled_dependents(
    catalog: tuple[ResolvedCatalogPackage, ...],
    name: PluginName,
    enabled: Iterable[tuple[PluginName, PluginVersion]],
) -> tuple[PluginName, ...]:
    """The enabled plugins whose required dependencies include `name`."""

    enabled_set = frozenset(enabled)
    found: list[PluginName] = []
    for package in catalog:
        if (package.name, package.version) not in enabled_set:
            continue
        if any(
            dependency.name == name and not dependency.optional
            for dependency in package.manifest.plugin_dependencies
        ):
            found.append(package.name)
    return tuple(sorted(frozenset(found)))


def require_context_disable_allowed(
    catalog: tuple[ResolvedCatalogPackage, ...],
    name: PluginName,
    enabled: Iterable[tuple[PluginName, PluginVersion]],
) -> None:
    """Refuse a Context-level disable of a core plugin or of one others need."""

    if any(package.name == name and package_is_core(package) for package in catalog):
        raise PluginDisableRefused(name, PluginDisableRefusalReason.CORE)
    dependents = enabled_dependents(catalog, name, enabled)
    if dependents:
        raise PluginDisableRefused(
            name, PluginDisableRefusalReason.DEPENDENTS, dependents
        )


def require_instance_deactivate_allowed(
    catalog: tuple[ResolvedCatalogPackage, ...],
    name: PluginName,
    enabled: Iterable[tuple[PluginName, PluginVersion]],
) -> None:
    """Refuse an Instance deactivate of a Builtin, which every start rebinds."""

    require_context_disable_allowed(catalog, name, enabled)
    if any(
        package.name == name
        and package.artifact_location is PluginArtifactLocation.BUILTIN
        for package in catalog
    ):
        raise PluginDisableRefused(name, PluginDisableRefusalReason.BUILTIN_INSTANCE)
