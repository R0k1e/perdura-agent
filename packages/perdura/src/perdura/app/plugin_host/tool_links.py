"""Visible-tool projection shared by production launch and catalog inspection."""

from perdura.abi.plugin.links import LinkMap
from perdura.abi.tool.specification import ToolSpec


def link_map_for_tools(tool_specs: tuple[ToolSpec, ...]) -> LinkMap:
    modules = frozenset(spec.module for spec in tool_specs if spec.module)
    top_level = frozenset(spec.name for spec in tool_specs if not spec.module)
    qualified = frozenset(
        f"{spec.module}.{spec.name}" for spec in tool_specs if spec.module
    )
    return LinkMap(
        visible_modules=modules,
        visible_top_level_tools=top_level,
        visible_tool_qualified_names=qualified,
    )
