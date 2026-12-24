from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.provider_registry import (
    ProviderRegistry,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackage
from perdura.infra.plugin.manager import PluginManager
from perdura.infra.plugin.package_archive import CanonicalPluginPackage
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    open_builtin_plugin_package_snapshot,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress

BUILTIN_PROVIDER_PLUGIN_NAMES = frozenset(
    {"claude-code-provider", "litellm", "openai-codex-provider"}
)
_PROVIDER_SURFACES = frozenset({PluginSurface.PROVIDER})


@contextmanager
def open_builtin_provider_packages(
    store: PluginPackageRootStore,
    packages: Iterable[CanonicalPluginPackage],
) -> Iterator[tuple[PluginPackage, ...]]:
    """Hold the provider Builtins, and only them, for the caller's scope."""

    with open_builtin_plugin_package_snapshot(
        store, packages, names=BUILTIN_PROVIDER_PLUGIN_NAMES
    ) as provider_packages:
        yield provider_packages


def build_builtin_provider_registry(
    provider_packages: tuple[PluginPackage, ...],
) -> ProviderRegistry:
    plugin_registry = PluginRegistry()
    _load_builtin_providers(plugin_registry, provider_packages)
    return plugin_registry.provider_registry


def _load_builtin_providers(
    plugin_registry: PluginRegistry,
    provider_packages: tuple[PluginPackage, ...],
) -> None:
    root_context = PluginContext(
        plugin_name="builtin-provider-registry",
        registry=plugin_registry,
        egress=host_configured_egress,
        allowed_surfaces=_PROVIDER_SURFACES,
    )
    manager = PluginManager(
        root_context,
        package_loader=lambda: provider_packages,
    )
    for package in provider_packages:
        manager.load_package(package, allowed_surfaces=_PROVIDER_SURFACES)


def build_builtin_plugin_registry(
    provider_packages: tuple[PluginPackage, ...],
) -> PluginRegistry:
    plugin_registry = PluginRegistry()
    _load_builtin_providers(plugin_registry, provider_packages)
    return plugin_registry


__all__ = [
    "BUILTIN_PROVIDER_PLUGIN_NAMES",
    "build_builtin_plugin_registry",
    "build_builtin_provider_registry",
    "open_builtin_provider_packages",
]
