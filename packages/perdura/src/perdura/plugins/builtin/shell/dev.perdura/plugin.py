"""Shell tool module plugin."""

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import kernel_registrar_document
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.abi.tool.availability import WORKERS_ONLY
from perdura.abi.tool.specification import ModuleTier
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.plugins.builtin.shell.docs import (
    SHELL_SESSION_SUMMARY,
    get_module_docs,
    get_module_shape_docs,
)
from perdura.plugins.builtin.shell.driver import (
    READ_AGAIN_ON_WAKE,
    SPAWN_TIMEOUT_GUIDANCE,
    SPAWN_WORK_ITEM_WAIT,
    ShellDriver,
    ShellExternalTool,
    ShellInvocationHandle,
    ShellNewSessionTool,
    ShellSessionHandle,
    ShellSudoTool,
)
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def register(ctx: PluginContext) -> None:
    register_builtin_tool_module(
        ctx,
        "shell",
        tools=(ShellNewSessionTool, ShellSudoTool, ShellExternalTool),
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
            TaughtPassage(module="work", passage=READ_AGAIN_ON_WAKE),
            TaughtPassage(module="work", passage=SPAWN_WORK_ITEM_WAIT),
            TaughtPassage(module="work", passage=SPAWN_TIMEOUT_GUIDANCE),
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


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("tool-shell"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("tool-shell")
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
