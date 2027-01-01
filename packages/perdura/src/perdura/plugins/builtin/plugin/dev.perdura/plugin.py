"""Plugin lifecycle tool modules workspace.plugins and workspace.plugins.dev."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    kernel_registrar_document,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.specification import ModuleTier
from perdura.plugins.builtin.plugin.docs import (
    get_dev_module_docs,
    get_module_docs,
    get_module_shape_docs,
    get_module_taught_passages,
    get_skill_taught_passages,
)
from perdura.plugins.builtin.plugin.execution_provider import PluginExecutionProvider
from perdura.plugins.builtin.plugin.plugin_tools import (
    INSTANCE_PLUGIN_TOOL_MODULE,
    PLUGIN_DEV_TOOL_MODULE,
    PLUGIN_TOOL_MODULE,
    PluginCheckoutTool,
    PluginInstallRemoteTool,
    PluginInstallTool,
    PluginListTool,
    PluginNewTool,
    PluginPackTool,
    PluginRemoveTool,
    PluginSearchTool,
)
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def register(ctx: PluginContext) -> None:
    register_builtin_tool_module(
        ctx,
        PLUGIN_TOOL_MODULE,
        tools=(
            PluginListTool,
            PluginSearchTool,
            PluginInstallTool,
            PluginInstallRemoteTool,
        ),
        module_docs=get_module_docs(),
        module_shape_docs=get_module_shape_docs(),
        parent_module_name="workspace",
        tier=ModuleTier.STANDARD,
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_plugin_execution_provider"
                ),
                PluginExecutionProvider.operation_declarations(),
            ),
        ),
        taught_passages=get_module_taught_passages(),
        skill_taught_passages=get_skill_taught_passages(),
    )
    # The context Plugin owns instance.plugins' documentation; this is the
    # module's catalog removal.
    register_builtin_tool_module(
        ctx,
        INSTANCE_PLUGIN_TOOL_MODULE,
        tools=(PluginRemoveTool,),
        handles=(),
    )
    register_builtin_tool_module(
        ctx,
        PLUGIN_DEV_TOOL_MODULE,
        tools=(PluginNewTool, PluginCheckoutTool, PluginPackTool),
        module_docs=get_dev_module_docs(),
        parent_module_name=PLUGIN_TOOL_MODULE,
    )
