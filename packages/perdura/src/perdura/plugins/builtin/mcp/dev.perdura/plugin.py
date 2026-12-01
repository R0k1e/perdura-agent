"""MCP tool module plugin."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.configuration import PluginConfigEditorKind
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginConfigProviderDocument,
    PluginConfigSurfaceDocument,
    PluginRuntimeConfigSurfaceDocument,
    kernel_registrar_document,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.abi.tool.specification import ModuleTier
from perdura.plugins.builtin.mcp.config_provider import (
    MCP_CONFIG_CREDENTIAL_FIELDS,
    MCP_CONFIG_INHERITANCE_UNITS,
    MCP_CONFIG_OPERATOR_OWNED_FIELDS,
)
from perdura.plugins.builtin.mcp.docs import get_module_docs, get_module_shape_docs
from perdura.plugins.builtin.mcp.driver import MCPDriver
from perdura.plugins.builtin.mcp.handles import (
    MCPCallHandle,
    MCPHandle,
    MCPListTool,
    MCPRegisterTool,
    MCPTool,
)
from perdura.plugins.builtin.mcp.identities import MCP_TOOL_MODULE
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def register(ctx: PluginContext) -> None:
    ctx.declare_runtime_config_surface(
        PluginRuntimeConfigSurfaceDocument(
            mcp_effective_servers_reader=PluginCallableReference(
                module="runtime_settings", attribute="read_effective_mcp_servers"
            ),
        )
    )
    ctx.declare_plugin_config_surface(
        PluginConfigSurfaceDocument(
            config_providers=(
                PluginConfigProviderDocument(
                    factory=PluginCallableReference(
                        module="factories", attribute="build_config_provider"
                    ),
                    editor_kind=PluginConfigEditorKind.MCP,
                    inheritance_units=MCP_CONFIG_INHERITANCE_UNITS,
                    operator_owned_fields=MCP_CONFIG_OPERATOR_OWNED_FIELDS,
                    credential_fields=MCP_CONFIG_CREDENTIAL_FIELDS,
                ),
            ),
        )
    )
    register_builtin_tool_module(
        ctx,
        MCP_TOOL_MODULE,
        tools=(MCPListTool, MCPRegisterTool, MCPTool),
        handles=(MCPCallHandle, MCPHandle),
        module_docs=get_module_docs(),
        tier=ModuleTier.STANDARD,
        module_shape_docs=get_module_shape_docs(),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_mcp_driver"
                ),
                MCPDriver.operation_declarations(),
                resource_type=MCPDriver.resource_type,
                held_handle_types=MCPDriver.held_handle_types,
            ),
        ),
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("tool-mcp"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("tool-mcp")
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
