"""Browser tool module plugin."""

from __future__ import annotations

from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE
from perdura.abi.plugin.configuration import PluginConfigEditorKind
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginConfigProviderDocument,
    PluginConfigSurfaceDocument,
    PluginRuntimeConfigSurfaceDocument,
    kernel_registrar_document,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.specification import ModuleTier
from perdura.plugins.builtin.browser.browser import (
    BrowserSession,
    BrowserTool,
    PageHandle,
)
from perdura.plugins.builtin.browser.browser_wait import BrowserWaitHandle
from perdura.plugins.builtin.browser.docs import (
    get_module_docs,
    get_module_shape_docs,
    get_module_taught_passages,
)
from perdura.plugins.builtin.browser.driver import BrowserDriver
from perdura.plugins.builtin.browser.input_devices import INPUT_HANDLE_CLASSES
from perdura.plugins.builtin.browser.locator_handle import LocatorHandle
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def register(ctx: PluginContext) -> None:
    ctx.declare_runtime_config_surface(
        PluginRuntimeConfigSurfaceDocument(
            browser_runtime_config_reader=PluginCallableReference(
                module="runtime_settings", attribute="read_browser_runtime_config"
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
                    editor_kind=PluginConfigEditorKind.BROWSER,
                ),
            ),
        )
    )
    register_builtin_tool_module(
        ctx,
        BROWSER_TOOL_MODULE,
        tools=(BrowserTool,),
        handles=(
            BrowserSession,
            PageHandle,
            LocatorHandle,
            BrowserWaitHandle,
            *INPUT_HANDLE_CLASSES,
        ),
        module_docs=get_module_docs(),
        tier=ModuleTier.OVERVIEW,
        module_shape_docs=get_module_shape_docs(),
        taught_passages=get_module_taught_passages(),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_browser_driver"
                ),
                BrowserDriver.operation_declarations(),
                resource_type=BrowserDriver.resource_type,
                held_handle_types=BrowserDriver.held_handle_types,
                binds_plugin_ui=True,
            ),
        ),
    )
