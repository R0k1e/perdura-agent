"""Plugin lifecycle tool modules workspace.plugins and workspace.plugins.dev."""

from __future__ import annotations

from perdura.abi.notice.message import EndpointMessageSource, Message, MessageAuthority
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    MessagePresentationRegistration,
    resolve_message_source_authority,
)
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginMessageGuideDocument,
    PluginMessageGuideSurfaceDocument,
    kernel_registrar_document,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.abi.tool.specification import ModuleTier
from perdura.plugins.builtin.plugin.docs import (
    get_dev_module_docs,
    get_module_docs,
    get_module_shape_docs,
    get_module_taught_passages,
    get_skill_taught_passages,
)
from perdura.plugins.builtin.plugin.execution_provider import PluginExecutionProvider
from perdura.plugins.builtin.plugin.plugin_tools import (
    INSTANCE_PLUGIN_TOOL_MODULE,
    PLUGIN_DEV_TOOL_MODULE,
    PLUGIN_TOOL_MODULE,
    PluginCheckoutTool,
    PluginInstallRemoteTool,
    PluginInstallTool,
    PluginListTool,
    PluginNewTool,
    PluginPackTool,
    PluginRemoveTool,
    PluginSearchTool,
)
from perdura.plugins.builtin.plugin.request_ui_guide import (
    request_ui_authoring_guide,
)
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def _request_ui_authoring_guide_for_requester(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Gate the per-job-UI authoring guide on the viewing Task's Requester.

    MBX-002/MBX-015: ``request_ui_authoring_guide`` (``plugins/builtin/plugin/
    request_ui_guide.py``) fires on any ``communication.message_posted``
    matching ``REQUEST_UI_MARKER`` regardless of sender, including the
    viewing Task's own message coming back as its own receipt. It is gated
    the same way ``requester_instruction_guide`` (``kernel/task/work_tool_guide.py``)
    already gates on ``USER`` authority; a parent Task's message is ``agent``
    data and asks for nothing. The gate is applied here, at the one place
    this package controls what the runtime registers. This wrapper does not replace
    the hand-written ``skill.activate`` signature or the fictional
    ``authoring_work`` variable reference that guide still renders; that
    remains a gap this package could not close within its file boundaries
    (see the delivery report).
    """

    source = message.meta.source
    if not isinstance(source, EndpointMessageSource):
        return ()
    from_user = (
        resolve_message_source_authority(source, context.endpoint_authorities)
        is MessageAuthority.USER
    )
    if not from_user:
        return ()
    return request_ui_authoring_guide(message, context)


def register(ctx: PluginContext) -> None:
    register_builtin_tool_module(
        ctx,
        PLUGIN_TOOL_MODULE,
        tools=(
            PluginListTool,
            PluginSearchTool,
            PluginInstallTool,
            PluginInstallRemoteTool,
        ),
        module_docs=get_module_docs(),
        module_shape_docs=get_module_shape_docs(),
        parent_module_name="workspace",
        tier=ModuleTier.STANDARD,
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_plugin_execution_provider"
                ),
                PluginExecutionProvider.operation_declarations(),
            ),
        ),
        taught_passages=get_module_taught_passages(),
        skill_taught_passages=get_skill_taught_passages(),
    )
    # The context Plugin owns instance.plugins' documentation; this is the
    # module's catalog removal.
    register_builtin_tool_module(
        ctx,
        INSTANCE_PLUGIN_TOOL_MODULE,
        tools=(PluginRemoveTool,),
        handles=(),
    )
    register_builtin_tool_module(
        ctx,
        PLUGIN_DEV_TOOL_MODULE,
        tools=(PluginNewTool, PluginCheckoutTool, PluginPackTool),
        module_docs=get_dev_module_docs(),
        parent_module_name=PLUGIN_TOOL_MODULE,
    )
    ctx.declare_message_guide_surface(
        PluginMessageGuideSurfaceDocument(
            contributions=(
                PluginMessageGuideDocument(
                    target=MESSAGE_POSTED,
                    contributor_id="request-ui-authoring",
                    contributor=PluginCallableReference(
                        module="dev.perdura/plugin.py",
                        attribute="_request_ui_authoring_guide_for_requester",
                    ),
                    injection_rule=(
                        "Runs when a communication.message_posted Message from "
                        "a user (USER authority) is projected "
                        "and its text matches REQUEST_UI_MARKER ('per-job ui', "
                        "case-insensitive) -- the Dashboard's own wire request "
                        "or the same ask in the Requester's own words. Adds one "
                        "call to activate the plugin-authoring Skill. Never "
                        "fires for the viewing Task's own posted message."
                    ),
                ),
                PluginMessageGuideDocument(
                    target=parse_message_name("plugin.plugin.tool_result"),
                    contributor_id="activation-config-guide",
                    contributor=PluginCallableReference(
                        module="activation_config_guide",
                        attribute="plugin_activation_config_guide",
                    ),
                    injection_rule=(
                        "Runs on this Task's own plugin.plugin.tool_result when "
                        "workspace.plugins.enable was refused because the package's "
                        "declared required configuration is not present -- the "
                        "error's exception_type is "
                        "PluginRequiredConfigMissingError and its agent_sentence "
                        "matches PluginManager's fixed missing-config wording "
                        "(MBX-011). Names workspace.plugins.configure for the missing field. "
                        "Never fires for any other activation failure, which "
                        "states its own agent_sentence with no further call."
                    ),
                ),
            )
        )
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("plugin"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("plugin")
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
