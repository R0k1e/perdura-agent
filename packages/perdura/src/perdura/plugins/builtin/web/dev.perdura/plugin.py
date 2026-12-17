"""Web tool module plugin."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.configuration import PluginConfigEditorKind
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginConfigProviderDocument,
    PluginConfigSurfaceDocument,
    kernel_registrar_document,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.abi.tool.specification import ModuleTier
from perdura.plugins.builtin.web.docs import (
    get_module_docs,
    get_module_shape_docs,
    get_module_taught_passages,
)
from perdura.plugins.builtin.web.driver import (
    WebDownloadDriver,
    WebDownloadFileTool,
    WebDownloadHandle,
    WebDownloadTool,
    WebRequestDriver,
    WebRequestHandle,
    WebRequestTool,
    WebSearchDriver,
    WebSearchHandle,
    WebSearchTool,
)
from perdura.plugins.builtin.web.request_guide import (
    declare_web_request_guide_surface,
)
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def register(ctx: PluginContext) -> None:
    declare_web_request_guide_surface(ctx)
    ctx.declare_plugin_config_surface(
        PluginConfigSurfaceDocument(
            config_providers=(
                PluginConfigProviderDocument(
                    factory=PluginCallableReference(
                        module="factories", attribute="build_config_provider"
                    ),
                    editor_kind=PluginConfigEditorKind.WEB_SEARCH,
                ),
            ),
        )
    )
    register_builtin_tool_module(
        ctx,
        "web",
        tools=(WebSearchTool, WebRequestTool, WebDownloadTool, WebDownloadFileTool),
        handles=(WebDownloadHandle, WebSearchHandle, WebRequestHandle),
        module_docs=get_module_docs(),
        tier=ModuleTier.STANDARD,
        module_shape_docs=get_module_shape_docs(),
        taught_passages=get_module_taught_passages(),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_web_request_driver"
                ),
                WebRequestDriver.operation_declarations(),
            ),
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_web_search_driver"
                ),
                WebSearchDriver.operation_declarations(),
            ),
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_web_download_driver"
                ),
                WebDownloadDriver.operation_declarations(),
                held_handle_types=frozenset({WebDownloadHandle.contract.handle_type}),
            ),
        ),
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("tool-web"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("tool-web")
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
