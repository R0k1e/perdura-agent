"""Built-in primitives plugin: the host-authoritative runtime primitive surface.

This plugin owns top-level Python primitives, ``me.packages`` and its package
operations, communication kernel operations and deterministic clock/entropy
boundaries.
Context tools own configuration statements.
"""

from __future__ import annotations

from perdura.abi.execution.verification import VERIFY_WORK_ITEM_SENTENCE
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import kernel_registrar_document
from perdura.abi.plugin.gateway_setup_calls import IM_MODULE_ROOT
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.abi.tool.communication_message import CommunicationMessageHandle
from perdura.abi.tool.specification import ModuleTier
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.abi.tool.visible_handles import (
    ApprovalRequestHandle as ApprovalRequestHandle,
)
from perdura.abi.tool.visible_handles import (
    ChannelHandle,
    ChannelReplyHandle,
    UserChannelHandle,
    UserChannelReplyHandle,
    channel_message_shape_docs,
    interaction_request_handle_classes,
    interaction_request_state_shape_doc,
    interaction_result_shape_docs,
)
from perdura.abi.tool.visible_handles import (
    ChooseManyRequestHandle as ChooseManyRequestHandle,
)
from perdura.abi.tool.visible_handles import (
    ChooseOneRequestHandle as ChooseOneRequestHandle,
)
from perdura.abi.tool.visible_handles import (
    ConfirmationRequestHandle as ConfirmationRequestHandle,
)
from perdura.abi.tool.visible_handles import (
    InputRequestHandle as InputRequestHandle,
)
from perdura.abi.tool.visible_handles import (
    SecretRequestHandle as SecretRequestHandle,
)
from perdura.plugins.builtin.primitives.determinism import DeterminismKernelOps
from perdura.plugins.builtin.primitives.execution_provider import (
    PrimitiveExecutionProvider,
)
from perdura.plugins.builtin.primitives.operation_provider import (
    OperationExecutionProvider,
)
from perdura.plugins.builtin.primitives.package import (
    PackageHandle,
    PackagesHandle,
)
from perdura.plugins.builtin.primitives.package_provider import PackageExecutionProvider
from perdura.plugins.builtin.primitives.primitives import (
    SUSPEND_WORK_ITEM_CLAUSE,
    InfoTool,
    SuspendTool,
)
from perdura.plugins.builtin.primitives.verify_tools import VerifyTool
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
    register_builtin_top_level_tools,
)
from perdura.plugins.tool.communication_docs import get_communication_module_docs
from perdura.plugins.tool.communication_send_result_visibility import (
    COMMUNICATION_SEND_TOOL_RESULT_ADMIT,
)


def register(ctx: PluginContext) -> None:
    """Register bundled top-level primitive tool contracts."""
    register_builtin_top_level_tools(
        ctx,
        tools=(
            InfoTool,
            SuspendTool,
        ),
        handles=(
            ChannelReplyHandle,
            ChannelHandle,
            CommunicationMessageHandle,
            UserChannelReplyHandle,
            UserChannelHandle,
        ),
        # ChannelMessageRow/MessagesPage/ThreadPage (CAP-007) are named once
        # here rather than once per channel-bearing Handle: every one of
        # ChannelHandle, ChannelReplyHandle, UserChannelHandle and
        # UserChannelReplyHandle names them by reference in its
        # messages()/thread() return.
        top_level_shape_docs=(("channel", channel_message_shape_docs()),),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_primitive_execution_provider"
                ),
                PrimitiveExecutionProvider.operation_declarations(),
            ),
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_operation_execution_provider"
                ),
                OperationExecutionProvider.operation_declarations(),
            ),
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_determinism_kernel_ops"
                ),
                DeterminismKernelOps.operation_declarations(),
            ),
        ),
        taught_passages=(
            TaughtPassage(module="work", passage=SUSPEND_WORK_ITEM_CLAUSE),
        ),
    )
    register_builtin_tool_module(
        ctx,
        IM_MODULE_ROOT,
        tools=(),
        handles=interaction_request_handle_classes(),
        module_docs=get_communication_module_docs(),
        tier=ModuleTier.OVERVIEW,
        module_shape_docs=(
            *interaction_result_shape_docs(),
            interaction_request_state_shape_doc(),
        ),
    )
    register_builtin_top_level_tools(
        ctx,
        handles=(PackagesHandle, PackageHandle),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_package_execution_provider"
                ),
                PackageExecutionProvider.operation_declarations(),
            ),
        ),
    )
    register_builtin_top_level_tools(
        ctx,
        tools=(VerifyTool,),
        taught_passages=(
            TaughtPassage(module="work", passage=VERIFY_WORK_ITEM_SENTENCE),
        ),
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("primitives"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("primitives"),
    admit=COMMUNICATION_SEND_TOOL_RESULT_ADMIT,
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
