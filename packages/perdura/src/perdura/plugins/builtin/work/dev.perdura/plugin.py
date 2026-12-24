"""Register the Context-owned Work surface through the canonical Plugin loader."""

from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import kernel_registrar_document
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.specification import ModuleTier
from perdura.plugins.builtin.work.docs import get_module_docs, get_module_shape_docs
from perdura.plugins.builtin.work.execution_provider import WorkExecutionProvider
from perdura.plugins.builtin.work.tools import (
    WorkCreateTool,
    WorkItemHandle,
)
from perdura.plugins.tool._module_plugin import register_builtin_tool_module


def register(ctx: PluginContext) -> None:
    register_builtin_tool_module(
        ctx,
        "work",
        tools=(WorkCreateTool,),
        handles=(WorkItemHandle,),
        module_docs=get_module_docs(),
        module_shape_docs=get_module_shape_docs(),
        tier=ModuleTier.STANDARD,
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_work_execution_provider"
                ),
                WorkExecutionProvider.operation_declarations(),
            ),
        ),
    )
