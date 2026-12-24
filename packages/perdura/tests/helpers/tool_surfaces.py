"""Register live Tool and Handle classes the way an admitted package does."""

from __future__ import annotations

from perdura.abi.plugin.declaration_document import PluginToolSurfaceDocument
from perdura.abi.plugin.declarations import PluginModuleDocsDeclaration
from perdura.abi.tool.definition import Tool
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.tool_admission import (
    handle_class_spec,
    require_handle_class,
    validated_tool_class_spec,
)
from tests.helpers.handle_classes import held_handle_binding


def register_tool_classes(
    registry: PluginRegistry,
    module: str,
    *,
    tools: tuple[type[Tool], ...] = (),
    handles: tuple[type, ...] = (),
    module_docs: tuple[PluginModuleDocsDeclaration, ...] = (),
    owner: str = "",
) -> None:
    registry.register_tool_surface(
        PluginToolSurfaceDocument(
            module=module,
            tools=tuple(
                validated_tool_class_spec(tool, module=module) for tool in tools
            ),
            handles=tuple(
                handle_class_spec(handle).model_copy(
                    update={
                        "binding": held_handle_binding(require_handle_class(handle))
                    }
                )
                for handle in handles
            ),
            module_docs=module_docs,
        ),
        owner=owner,
    )
