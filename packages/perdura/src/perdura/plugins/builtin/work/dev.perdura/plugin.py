"""Register the Context-owned Work surface through the canonical Plugin loader."""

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
from perdura.plugins.builtin.work.docs import get_module_docs, get_module_shape_docs
from perdura.plugins.builtin.work.execution_provider import WorkExecutionProvider
from perdura.plugins.builtin.work.tools import (
    WorkCreateTool,
    WorkItemHandle,
)
from perdura.plugins.builtin.work.tools.work_handle import ABSOLUTE_TIMER_WAIT
from perdura.plugins.tool._module_plugin import register_builtin_tool_module
from perdura.plugins.tool.communication_send_result_visibility import (
    COMMUNICATION_SEND_TOOL_RESULT_ADMIT,
)


def register(ctx: PluginContext) -> None:
    register_builtin_tool_module(
        ctx,
        "work",
        tools=(WorkCreateTool,),
        handles=(WorkItemHandle,),
        module_docs=get_module_docs(),
        module_shape_docs=get_module_shape_docs(),
        tier=ModuleTier.STANDARD,
        taught_passages=(
            TaughtPassage(
                module="events.source.timer",
                passage=ABSOLUTE_TIMER_WAIT,
                availability=WORKERS_ONLY,
            ),
        ),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_work_execution_provider"
                ),
                WorkExecutionProvider.operation_declarations(),
            ),
        ),
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("tool-work"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("tool-work"), admit=COMMUNICATION_SEND_TOOL_RESULT_ADMIT
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
