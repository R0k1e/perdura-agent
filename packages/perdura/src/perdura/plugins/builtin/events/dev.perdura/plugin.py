"""Events plugin registration with no plugin-owned runtime authority."""

from __future__ import annotations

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
from perdura.abi.tool.specification import ModuleTier
from perdura.plugins.builtin.events.docs import (
    EVENTS_TAUGHT_PASSAGES,
    get_action_module_docs,
    get_file_module_docs,
    get_module_docs,
    get_module_shape_docs,
    get_source_module_docs,
    get_timer_module_docs,
    get_webhook_module_docs,
    get_webhook_module_shape_docs,
)
from perdura.plugins.builtin.events.events import (
    EventSubscriptionHandle,
    FileWatchSourceTool,
    ListSubscriptionsTool,
    ListWebhookEndpointsTool,
    MsgActionBuilderTool,
    RegisterWebhookEndpointTool,
    RemoveWebhookEndpointTool,
    SpawnActionBuilderTool,
    SubscribeTool,
    TimerAfterSourceTool,
    TimerAtSourceTool,
    TimerCronSourceTool,
    TimerEverySourceTool,
    UnsubscribeTool,
    WebhookSourceTool,
)
from perdura.plugins.builtin.events.execution_provider import EventExecutionProvider
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def register(ctx: PluginContext) -> None:
    register_builtin_tool_module(
        ctx,
        "events",
        tools=(ListSubscriptionsTool, SubscribeTool, UnsubscribeTool),
        handles=(EventSubscriptionHandle,),
        module_docs=get_module_docs(),
        taught_passages=EVENTS_TAUGHT_PASSAGES,
        tier=ModuleTier.OVERVIEW,
        module_shape_docs=get_module_shape_docs(),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_event_execution_provider"
                ),
                EventExecutionProvider.operation_declarations(),
            ),
        ),
    )
    register_builtin_tool_module(
        ctx,
        "events.webhook",
        tools=(
            RegisterWebhookEndpointTool,
            ListWebhookEndpointsTool,
            RemoveWebhookEndpointTool,
        ),
        module_docs=get_webhook_module_docs(),
        module_shape_docs=get_webhook_module_shape_docs(),
        parent_module_name="events",
    )
    register_builtin_tool_module(
        ctx,
        "events.action",
        tools=(MsgActionBuilderTool, SpawnActionBuilderTool),
        module_docs=get_action_module_docs(),
        parent_module_name="events",
    )
    register_builtin_tool_module(
        ctx,
        "events.source",
        tools=(WebhookSourceTool,),
        module_docs=get_source_module_docs(),
        parent_module_name="events",
    )
    register_builtin_tool_module(
        ctx,
        "events.source.timer",
        tools=(
            TimerAfterSourceTool,
            TimerEverySourceTool,
            TimerAtSourceTool,
            TimerCronSourceTool,
        ),
        handles=(EventSubscriptionHandle,),
        module_docs=get_timer_module_docs(),
        parent_module_name="events.source",
    )
    register_builtin_tool_module(
        ctx,
        "events.source.file",
        tools=(FileWatchSourceTool,),
        handles=(EventSubscriptionHandle,),
        module_docs=get_file_module_docs(),
        parent_module_name="events.source",
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("tool-events"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("tool-events")
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)


__all__ = ["message_definitions", "message_presentations", "register"]
