"""Weixin plugin entrypoint."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginGatewayCallback,
    PluginGatewaySurfaceDocument,
    gateway_metadata,
)
from perdura.abi.plugin.gateway_setup_calls import IM_MODULE_ROOT
from perdura.abi.plugin.im_setup_handle import IMSetupHandle
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.plugins.builtin.im.docs import (
    SETTLE_WAKE_PASSAGES,
    get_setup_module_docs,
    render_im_provider_spec,
)
from perdura.plugins.builtin.im.setup_guide import declare_setup_guide_surface
from perdura.plugins.builtin.weixin.provider import build_provider_declaration
from perdura.plugins.builtin.weixin.setup_tools import (
    WEIXIN_SETUP_MODULE,
    WEIXIN_SETUP_TOOLS,
)
from perdura.plugins.tool._module_plugin import register_builtin_tool_module


def register(ctx: PluginContext) -> None:
    register_builtin_tool_module(
        ctx, IM_MODULE_ROOT, tools=(), handles=(IMSetupHandle,)
    )
    spec = gateway_metadata(build_provider_declaration()).model_copy(
        update={
            "runtime_methods": frozenset(
                {
                    PluginGatewayCallback.PERMISSION_IDENTITY,
                    PluginGatewayCallback.BUILD_STARTUP_ADAPTER,
                    PluginGatewayCallback.BUILD_RESTORED_ADAPTER,
                    PluginGatewayCallback.PERSIST_RUNTIME_CONFIG,
                    PluginGatewayCallback.NEEDS_INTERACTIVE_LOGIN,
                    PluginGatewayCallback.RUN_SETUP_SESSION,
                    PluginGatewayCallback.VERIFY_CONNECTIVITY,
                }
            ),
        }
    )
    declare_setup_guide_surface(ctx, plugin_name("weixin"), spec)
    ctx.declare_gateway_surface(
        PluginGatewaySurfaceDocument(
            factory=PluginCallableReference(
                module="factories", attribute="build_gateway"
            ),
            metadata=spec,
        )
    )
    module_docs = ModuleDocs(
        prompt_summary="Set up Weixin profiles and discover conversations.",
        info_doc="setup_handle = await comms.weixin.setup.begin(name='main', scope='context')\nstate = await setup_handle.get(); attach the QR with files=[state['artifacts']['qr_artifact']] when you message the person. If setup only supplies a link in state['artifacts']['qr_content'], include it in the message text. Then call setup_handle.settle() and wait on that Handle to be woken once when the session ends.\nIf setup expires, fails or is cancelled, call comms.weixin.setup.refresh(state['session_id']) for a new challenge. A later transport failure does not require a fresh setup.\nAfter setup, use the configured-profile flow in await man('comms'); activation without chat_id greets the verified setup person, and with chat_id=its session_id greets that discovered conversation.\n"
        + render_im_provider_spec(spec),
    )
    register_builtin_tool_module(
        ctx,
        "comms.weixin",
        tools=(),
        handles=(),
        module_docs=module_docs,
        parent_module_name=IM_MODULE_ROOT,
        taught_passages=SETTLE_WAKE_PASSAGES,
    )
    register_builtin_tool_module(
        ctx,
        WEIXIN_SETUP_MODULE,
        tools=WEIXIN_SETUP_TOOLS,
        module_docs=get_setup_module_docs("weixin"),
        parent_module_name="comms.weixin",
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("weixin"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("weixin")
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
