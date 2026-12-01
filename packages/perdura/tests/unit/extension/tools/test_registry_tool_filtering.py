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


def test_builtin_module_specs_can_be_filtered_for_benchmark() -> None:
    registry = _registry()
    specs = registry.build_module_specs({"wiki", "shell"})

    module_names = {str(spec.module_name) for spec in specs if spec.module_name}
    assert module_names == {"wiki", "shell"}


def test_builtin_module_specs_can_hide_dev_modules() -> None:
    registry = _registry()
    specs = registry.build_module_specs({"wiki", "shell"}, disabled_modules={"shell"})

    module_names = {str(spec.module_name) for spec in specs if spec.module_name}
    assert module_names == {"wiki"}


def test_top_level_tool_specs_can_be_filtered_for_benchmark() -> None:
    registry = _registry()
    specs = registry.build_top_level_tool_specs(
        {
            "man",
            # A qualified name is never a valid top-level filter value --
            # top-level tools are filtered by their bare name (`tool_class.
            # contract.name`), matching the sandbox binding they actually get.
            "file.show",
        }
    )

    class_names = {str(spec["cls"]) for spec in specs}
    assert class_names == {"InfoTool"}


def test_top_level_tool_specs_can_hide_disabled_tools() -> None:
    registry = _registry()
    specs = registry.build_top_level_tool_specs(
        {"man", "show"},
        disabled_tools={"man"},
    )

    class_names = {str(spec["cls"]) for spec in specs}
    assert class_names == {"ShowTool"}


def test_show_is_filtered_as_a_bare_top_level_tool_with_no_owning_module() -> None:
    """CAT-004: `show`
    (file's sole tool) is a bare top-level primitive; `file` dissolved, so no
    module filter reaches it any more, only the top-level tool filter does."""
    registry = _registry()

    module_specs = registry.build_module_specs({"file"})
    old_qualified_filter = registry.build_top_level_tool_specs(
        {"show_file", "file.show"}
    )
    top_level_specs = registry.build_top_level_tool_specs({"show"})

    # build_module_specs always appends one handle-class-only spec carrying
    # no module name (build_handle_class_module_spec); filtering it out by
    # its empty module_name is the existing idiom every other module-name
    # assertion in this file already applies.
    assert {str(spec.module_name) for spec in module_specs if spec.module_name} == set()
    assert old_qualified_filter == []
    assert {str(spec["cls"]) for spec in top_level_specs} == {"ShowTool"}
