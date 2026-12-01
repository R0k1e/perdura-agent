"""Email gateway plugin entrypoint."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginGatewayCallback,
    PluginGatewaySurfaceDocument,
    gateway_metadata,
    kernel_registrar_document,
)
from perdura.abi.plugin.gateway_setup_calls import IM_MODULE_ROOT
from perdura.abi.plugin.im_setup_handle import IMSetupHandle
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.plugins.builtin.email.connect_driver import EmailConnectDriver
from perdura.plugins.builtin.email.connect_handle import ConnectTool, EmailConnectHandle
from perdura.plugins.builtin.email.docs import get_module_docs, get_module_shape_docs
from perdura.plugins.builtin.email.execution_provider import EmailExecutionProvider
from perdura.plugins.builtin.email.provider import build_provider_declaration
from perdura.plugins.builtin.email.setup_tools import (
    EMAIL_SETUP_MODULE,
    EMAIL_SETUP_TOOLS,
)
from perdura.plugins.builtin.email.tool import (
    EMAIL_TOOL_MODULE,
    EmailHandle,
    EmailMessageHandle,
)
from perdura.plugins.builtin.im.docs import get_setup_module_docs
from perdura.plugins.builtin.im.setup_guide import declare_setup_guide_surface
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def register(ctx: PluginContext) -> None:
    register_builtin_tool_module(
        ctx, IM_MODULE_ROOT, tools=(), handles=(IMSetupHandle,)
    )
    register_builtin_tool_module(
        ctx,
        EMAIL_TOOL_MODULE,
        tools=(ConnectTool,),
        handles=(EmailMessageHandle, EmailHandle, EmailConnectHandle),
        module_docs=get_module_docs(),
        module_shape_docs=get_module_shape_docs(),
        parent_module_name=IM_MODULE_ROOT,
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_email_execution_provider"
                ),
                EmailExecutionProvider.operation_declarations(),
            ),
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_email_connect_driver"
                ),
                EmailConnectDriver.operation_declarations(),
            ),
        ),
    )
    register_builtin_tool_module(
        ctx,
        EMAIL_SETUP_MODULE,
        tools=EMAIL_SETUP_TOOLS,
        module_docs=get_setup_module_docs("email").model_copy(
            update={
                "info_doc": (
                    "Pass a short profile name as name and the mailbox address as email_address. "
                    "Read the setup handle with get(). "
                    "For Microsoft, show the verification page and code. "
                    "A Microsoft mailbox sends through Microsoft's mail interface. "
                    "Call settle() and read get() on the returned Handle. "
                    "If a second code appears, show it for sending permission, then settle that Handle. "
                    "Connect with the result's name once its status is completed. "
                    "Call refresh() after an expired, failed or cancelled Microsoft sign-in for a fresh challenge."
                )
            }
        ),
        parent_module_name=EMAIL_TOOL_MODULE,
    )
    spec = gateway_metadata(build_provider_declaration()).model_copy(
        update={
            "runtime_methods": frozenset(
                {
                    PluginGatewayCallback.PERMISSION_IDENTITY,
                    PluginGatewayCallback.NEEDS_INTERACTIVE_LOGIN,
                    PluginGatewayCallback.RUN_SETUP_SESSION,
                }
            )
        }
    )
    ctx.declare_gateway_surface(
        PluginGatewaySurfaceDocument(
            factory=PluginCallableReference(
                module="factories", attribute="build_gateway"
            ),
            metadata=spec,
        )
    )
    declare_setup_guide_surface(ctx, plugin_name("email"), spec)


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("email"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("email")
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
