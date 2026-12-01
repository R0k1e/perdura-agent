"""Telegram plugin entrypoint."""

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
from perdura.abi.plugin.interaction_protocol import PERSON_PRESENT_TOOL_MODULE
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.plugins.builtin.im.docs import (
    SETTLE_WAKE_PASSAGES,
    get_setup_module_docs,
    render_im_provider_spec,
)
from perdura.plugins.builtin.im.setup_guide import declare_setup_guide_surface
from perdura.plugins.builtin.telegram.provider import build_provider_declaration
from perdura.plugins.builtin.telegram.setup_tools import (
    TELEGRAM_SETUP_MODULE,
    TELEGRAM_SETUP_TOOLS,
)
from perdura.plugins.tool._module_plugin import register_builtin_tool_module

_MISSING_BOT_PERSON_PRESENT = (
    "When the token is missing, create the request on an IM session handle you "
    "hold, request = await session.request_secret(title='Collect Telegram bot token', "
    "body='Provide the Telegram bot token from BotFather.', "
    "fields=['telegram_bot_token'], scope='context'), preserve the returned handle, "
    "and read await request.get() on the held request Handle after the person answers. Bind ref = (await request.get())['secret_refs']['telegram_bot_token'], then pass token=ref to comms.telegram.setup.begin(name='main', scope='context', token=ref)."
)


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
                    PluginGatewayCallback.VERIFY_CONNECTIVITY,
                }
            ),
        }
    )
    declare_setup_guide_surface(ctx, plugin_name("telegram"), spec)
    ctx.declare_gateway_surface(
        PluginGatewaySurfaceDocument(
            factory=PluginCallableReference(
                module="factories", attribute="build_gateway"
            ),
            metadata=spec,
        )
    )
    module_docs = ModuleDocs(
        prompt_summary="Set up Telegram profiles and discover conversations.",
        info_doc="\n".join(
            (
                "If you hold the bot token, pass it as token= to setup.begin(name='main', scope='context', token=token). Otherwise request it as described below. Read setup_handle.get() for setup state; then setup_handle.settle() returns the final-state Handle and wait on that Handle to be woken once when the session ends.",
                _MISSING_BOT_PERSON_PRESENT,
                "Use the configured-profile flow in await man('comms') after setup.",
                render_im_provider_spec(spec),
            )
        ),
    )
    register_builtin_tool_module(
        ctx,
        "comms.telegram",
        tools=(),
        handles=(),
        module_docs=module_docs,
        parent_module_name=IM_MODULE_ROOT,
        taught_passages=(
            *SETTLE_WAKE_PASSAGES,
            TaughtPassage(
                module=PERSON_PRESENT_TOOL_MODULE,
                passage=_MISSING_BOT_PERSON_PRESENT,
            ),
        ),
    )
    register_builtin_tool_module(
        ctx,
        TELEGRAM_SETUP_MODULE,
        tools=TELEGRAM_SETUP_TOOLS,
        module_docs=get_setup_module_docs("telegram"),
        parent_module_name="comms.telegram",
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("telegram"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("telegram")
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
