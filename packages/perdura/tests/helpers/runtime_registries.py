from __future__ import annotations

from perdura.abi.plugin.surfaces import PluginSurfaceSet
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.provider_registry import ProviderRegistry
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.plugin.manager import PluginManager
from perdura.infra.runtime import builtin_plugin_registry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher

from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.mock_provider import register_test_mock_provider
from helpers.shell_runtime import default_shell_runtime_services


def probe_builtin_plugin_registry(
    allowed_surfaces: PluginSurfaceSet,
) -> PluginRegistry:
    registry = PluginRegistry()
    root_context = PluginContext(
        plugin_name="builtin-registry-probe",
        egress=host_configured_egress,
        registry=registry,
        allowed_surfaces=allowed_surfaces,
        driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        shell_runtime=default_shell_runtime_services(),
    )
    manager = PluginManager(
        root_context,
        package_loader=builtin_plugin_package_snapshot,
    )
    for plugin in builtin_plugin_package_snapshot():
        status = manager.load_package(plugin, allowed_surfaces=allowed_surfaces)
        if status.status is not PluginLoadStatus.LOADED:
            raise AssertionError(
                "probe_builtin_plugin_registry: a builtin package must load "
                f"against the probe host services; plugin={plugin.manifest.name!r} "
                f"surfaces={sorted(surface.value for surface in allowed_surfaces)!r} "
                f"status={status.status.value!r} diagnostics={status.diagnostics!r}"
            )
    root_context.validate_all_contract_references()
    return registry


def build_test_provider_registry() -> ProviderRegistry:
    registry = builtin_plugin_registry.build_builtin_provider_registry(
        tuple(
            package
            for package in builtin_plugin_package_snapshot()
            if str(package.manifest.name)
            in builtin_plugin_registry.BUILTIN_PROVIDER_PLUGIN_NAMES
        )
    )
    register_test_mock_provider(registry)
    return registry
