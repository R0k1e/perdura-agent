"""Registration-completeness guard for builtin sandbox tools.

A tool that is implemented and documented but never added to a module's
registration tuple is invisible at runtime: the sandbox raises AttributeError
while the prompt advertises it. This test closes that gap by asserting that
every ``@builtin_tool``-decorated class reachable from the production
registration graph is actually registered under its declared module.

Coverage boundary: building the full registry imports every plugin's import
graph, which loads each plugin's tools module. Orphan tools co-located with
registered tools in those modules therefore become visible to
``Tool.__subclasses__()`` and are checked here.
"""

from __future__ import annotations

from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM
from perdura.abi.tool.definition import Tool
from perdura.abi.tool.specification import ToolSpec
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress

_BUILTIN_TOOL_MODULE_MARKER = "__perdura_builtin_tool_module__"


def _setup_plugin_registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry


def _all_tool_subclasses() -> set[type[Tool]]:
    discovered: set[type[Tool]] = set()
    pending: list[type[Tool]] = list(Tool.__subclasses__())
    while pending:
        current = pending.pop()
        if current in discovered:
            continue
        discovered.add(current)
        pending.extend(current.__subclasses__())
    return discovered


def _declared_qualified_name(tool_class: type[Tool]) -> str:
    module = tool_class.__dict__[_BUILTIN_TOOL_MODULE_MARKER]
    contract = getattr(tool_class, "contract", None)
    if not isinstance(contract, ToolSpec):
        raise TypeError(
            f"{tool_class.__module__}.{tool_class.__name__} is decorated with "
            f"@builtin_tool but exposes no ToolSpec class contract; cannot derive "
            f"its qualified name."
        )
    if not module:
        return contract.name
    return f"{module}.{contract.name}"


def test_every_decorated_builtin_tool_is_registered() -> None:
    """No @builtin_tool class is left out of its module registration tuple."""
    registry = _setup_plugin_registry()
    registered = {spec.qualified_name for spec in registry.iter_tool_specs()}

    decorated = [
        tool_class
        for tool_class in _all_tool_subclasses()
        if _BUILTIN_TOOL_MODULE_MARKER in tool_class.__dict__
    ]
    unregistered = sorted(
        _declared_qualified_name(tool_class)
        for tool_class in decorated
        if _declared_qualified_name(tool_class) not in registered
    )

    assert unregistered == [], (
        "These @builtin_tool classes are implemented but absent from their "
        f"module registration tuple, so they fail at runtime: {unregistered}"
    )


def _platforms_with_setup_tools(registry: PluginRegistry) -> set[str]:
    return {
        spec.qualified_name.split(".")[1]
        for spec in registry.iter_tool_specs()
        if spec.qualified_name.startswith("comms.") and ".setup." in spec.qualified_name
    }


def test_only_a_gateway_plugin_that_registered_setup_tools_exposes_them() -> None:
    """A gateway declaration alone never implies an onboarding tool surface.

    Each gateway plugin registers its own ``comms.<platform>.setup`` tools, so the
    exposed surface is the registration itself. The host-owned Dashboard gateway
    declares a provider spec and registers none, and must therefore have no
    setup module.
    """
    registry = _setup_plugin_registry()

    declared_platforms = {spec.platform for spec in registry.list_gateway_specs()}
    platforms_with_setup = _platforms_with_setup_tools(registry)

    assert DASHBOARD_PLATFORM in declared_platforms
    assert DASHBOARD_PLATFORM not in platforms_with_setup
    assert platforms_with_setup == {"email", "feishu", "telegram", "weixin"}
