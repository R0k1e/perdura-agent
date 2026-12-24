from __future__ import annotations

from helpers.builtin_plugins import register_standard_plugins
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry


def test_a_process_receives_only_its_visible_tools_and_every_handle() -> None:
    registry = _registry()
    visible = tuple(
        spec
        for spec in registry.iter_tool_specs()
        if spec.module == "wiki" or spec.qualified_name == "show"
    )

    modules = registry.sandbox_modules(visible)

    assert [module.module_name for module in modules] == ["wiki", ""]
    assert modules[-1].tools == ()
    assert modules[-1].handles == registry.iter_handle_classes()
    assert [tool.cls for tool in registry.sandbox_top_level_tools(visible)] == [
        "ShowTool"
    ]
