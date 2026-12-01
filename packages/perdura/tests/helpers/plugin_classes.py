"""Explicit runtime class demand for implementation-contract acceptance tests."""

from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.sandbox_bindings import ToolClassSpec
from perdura.abi.tool.definition import Tool
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER


def resolve_tool_class(declaration: ToolClassSpec) -> type[Tool]:
    package = declaration.package
    if package is None:
        raise ValueError("An admitted Tool binding must name its package")
    resolved = PLUGIN_MODULE_LOADER.resolve(
        package,
        PluginCallableReference(module=declaration.module, attribute=declaration.cls),
    )
    if not isinstance(resolved, type) or not issubclass(resolved, Tool):
        raise TypeError("The admitted Tool reference must resolve to a Tool class")
    return resolved
