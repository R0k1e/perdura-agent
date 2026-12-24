"""Web tool module plugin."""

from __future__ import annotations

from perdura.abi.plugin.configuration import PluginConfigEditorKind
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginConfigProviderDocument,
    PluginConfigSurfaceDocument,
    kernel_registrar_document,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.specification import ModuleTier
from perdura.plugins.builtin.web.docs import (
    get_module_docs,
    get_module_shape_docs,
)
from perdura.plugins.builtin.web.driver import (
    WebDownloadDriver,
    WebDownloadHandle,
    WebDownloadTool,
    WebRequestDriver,
    WebRequestHandle,
    WebRequestTool,
    WebSearchDriver,
    WebSearchHandle,
    WebSearchTool,
)
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def register(ctx: PluginContext) -> None:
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
        tools=(WebSearchTool, WebRequestTool, WebDownloadTool),
        handles=(WebDownloadHandle, WebSearchHandle, WebRequestHandle),
        module_docs=get_module_docs(),
        tier=ModuleTier.STANDARD,
        module_shape_docs=get_module_shape_docs(),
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
