"""The context a Plugin factory gets when a test needs nothing else of it."""

from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_context import PluginRuntimeContext
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER


def bare_runtime_context(package: PluginModulePackage) -> PluginRuntimeContext:
    return PluginRuntimeContext(
        plugin_name=str(package.name),
        instance_key=None,
        implementations=PluginImplementations(
            module_loader=PLUGIN_MODULE_LOADER.load_module
        ).for_package(package),
        gateway_specs=PluginRegistry(),
    )
