"""IM tool surface plugin."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.configuration import PluginConfigEditorKind
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginConfigProviderDocument,
    PluginGatewaySurfaceDocument,
    PluginRuntimeConfigSurfaceDocument,
    gateway_metadata,
    kernel_registrar_document,
)
from perdura.abi.plugin.gateway_setup_calls import IM_MODULE_ROOT
from perdura.abi.plugin.im_activation_handle import IMActivationHandle
from perdura.abi.plugin.im_config_view import (
    IM_CONFIG_INHERITANCE_UNITS,
    IM_CONFIG_OPERATOR_OWNED_FIELDS,
)
from perdura.abi.plugin.im_setup_handle import IMSetupHandle
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.abi.tool.communication_message import CommunicationMessageHandle
from perdura.abi.tool.visible_handles import (
    ApprovalRequestHandle as ApprovalRequestHandle,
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
from perdura.abi.tool.visible_handles import interaction_request_handle_classes
from perdura.plugins.builtin.im.configured_profile_guide import (
    declare_configured_profile_guide_surface,
)
from perdura.plugins.builtin.im.dashboard_im import build_dashboard_im_spec
from perdura.plugins.builtin.im.docs import (
    get_module_shape_docs,
    get_module_taught_passages,
)
from perdura.plugins.builtin.im.execution_provider import IMExecutionProvider
from perdura.plugins.builtin.im.im import (
    IMConfiguredProfileHandle,
    IMSessionHandle,
    ListConfiguredTool,
)
from perdura.plugins.builtin.im.setup_driver import IMSetupDriver
from perdura.plugins.builtin.im.setup_session_settled_message import (
    build_im_setup_session_settled_definition,
)
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
    register_builtin_top_level_tools,
)
from perdura.plugins.tool.communication_send_result_visibility import (
    COMMUNICATION_SEND_TOOL_RESULT_ADMIT,
)


def register(ctx: PluginContext) -> None:
    register_builtin_top_level_tools(ctx, handles=(CommunicationMessageHandle,))
    ctx.declare_gateway_surface(
        PluginGatewaySurfaceDocument(
            factory=PluginCallableReference(
                module="factories", attribute="build_gateway"
            ),
            metadata=gateway_metadata(build_dashboard_im_spec()),
        )
    )
    ctx.declare_runtime_config_surface(
        PluginRuntimeConfigSurfaceDocument(
            im_config_provider=PluginConfigProviderDocument(
                factory=PluginCallableReference(
                    module="factories", attribute="build_config_provider"
                ),
                editor_kind=PluginConfigEditorKind.IM,
                inheritance_units=IM_CONFIG_INHERITANCE_UNITS,
                operator_owned_fields=IM_CONFIG_OPERATOR_OWNED_FIELDS,
                gateway_credential_field="profiles",
            ),
        )
    )
    declare_configured_profile_guide_surface(ctx)
    register_builtin_tool_module(
        ctx,
        IM_MODULE_ROOT,
        tools=(ListConfiguredTool,),
        handles=(
            IMSessionHandle,
            IMConfiguredProfileHandle,
            IMSetupHandle,
            IMActivationHandle,
            *interaction_request_handle_classes(),
        ),
        module_shape_docs=get_module_shape_docs(),
        taught_passages=get_module_taught_passages(),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_im_execution_provider"
                ),
                IMExecutionProvider.operation_declarations(),
            ),
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_im_setup_driver"
                ),
                IMSetupDriver.operation_declarations(),
            ),
        ),
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("im"), scope=MessageScope.CONTEXT
)

_MESSAGE_DEFINITION_1 = build_im_setup_session_settled_definition(
    scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (
            _MESSAGE_DEFINITION_0,
            _MESSAGE_DEFINITION_1,
        )
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("im"),
    admit=COMMUNICATION_SEND_TOOL_RESULT_ADMIT,
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
