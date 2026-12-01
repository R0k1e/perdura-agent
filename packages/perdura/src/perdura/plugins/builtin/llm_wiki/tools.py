from __future__ import annotations

from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import kernel_registrar_document
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.specification import ModuleTier
from perdura.plugins.builtin.llm_wiki.docs import (
    get_module_docs,
    get_module_shape_docs,
    get_module_taught_passages,
)
from perdura.plugins.builtin.llm_wiki.memory_driver import (
    MemoryDriver,
    ReadMemoryTool,
    SearchMemoryTool,
    WriteMemoryTool,
)
from perdura.plugins.tool._module_plugin import register_builtin_tool_module


def register_tool_surface(ctx: PluginContext) -> None:
    """Register the wiki module tool surface owned by the LLM-Wiki plugin.

    The driver takes no runtime: registration is process-wide while a bound
    runtime belongs to one Job, so each operation reads the Job's own runtime
    from the Step context it already receives.
    """

    register_builtin_tool_module(
        ctx,
        "wiki",
        tools=(
            WriteMemoryTool,
            SearchMemoryTool,
            ReadMemoryTool,
        ),
        module_docs=get_module_docs(),
        tier=ModuleTier.STANDARD,
        module_shape_docs=get_module_shape_docs(),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_memory_driver"
                ),
                MemoryDriver.operation_declarations(),
            ),
        ),
        taught_passages=get_module_taught_passages(),
    )
