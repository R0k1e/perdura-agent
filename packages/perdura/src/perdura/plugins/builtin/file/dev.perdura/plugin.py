"""File tool plugin.

CAT-004: `show` is a bare top-level primitive -- the one member of its group verified
safe to flatten (single tool, no other name="show" registration anywhere in the builtin
tree). The `file` module itself dissolves: it owned exactly one file-inspection tool, so
once that tool is bare there is no longer a module left to document.
"""

from __future__ import annotations

from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    kernel_registrar_document,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.plugins.builtin.file.docs import get_show_shape_docs
from perdura.plugins.builtin.file.driver import FileDriver
from perdura.plugins.builtin.file.file_ops import ShowTool
from perdura.plugins.tool._module_plugin import (
    register_builtin_top_level_tools,
)


def register(ctx: PluginContext) -> None:
    register_builtin_top_level_tools(
        ctx,
        tools=(ShowTool,),
        top_level_shape_docs=(("show", get_show_shape_docs()),),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_file_driver"
                ),
                FileDriver.operation_declarations(),
            ),
        ),
    )
