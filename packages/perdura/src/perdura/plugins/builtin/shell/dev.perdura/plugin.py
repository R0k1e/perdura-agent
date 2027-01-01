"""Shell tool module plugin."""

from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import kernel_registrar_document
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.availability import WORKERS_ONLY
from perdura.abi.tool.specification import ModuleTier
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.plugins.builtin.shell.docs import (
    SHELL_SESSION_SUMMARY,
    get_module_docs,
    get_module_shape_docs,
)
from perdura.plugins.builtin.shell.driver import (
    ShellDriver,
    ShellExternalTool,
    ShellInvocationHandle,
    ShellNewSessionTool,
    ShellSessionHandle,
    ShellSpawnTool,
    ShellSudoTool,
)
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def register(ctx: PluginContext) -> None:
    register_builtin_tool_module(
        ctx,
        "shell",
        tools=(
            ShellSpawnTool,
            ShellNewSessionTool,
            ShellSudoTool,
            ShellExternalTool,
        ),
        handles=(ShellInvocationHandle, ShellSessionHandle),
        module_docs=get_module_docs(),
        tier=ModuleTier.STANDARD,
        module_shape_docs=get_module_shape_docs(),
        taught_passages=(
            TaughtPassage(
                module="shell",
                passage=SHELL_SESSION_SUMMARY,
                availability=WORKERS_ONLY,
                replacement="shell offers the displayed one-shot commands with justification and approval.",
            ),
        ),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_shell_driver"
                ),
                ShellDriver.operation_declarations(),
                resource_type=ShellDriver.resource_type,
                held_handle_types=ShellDriver.held_handle_types,
            ),
        ),
    )
