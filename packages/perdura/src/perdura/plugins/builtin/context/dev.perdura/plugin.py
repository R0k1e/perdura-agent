"""Register the native Context surface through the canonical Plugin loader."""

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
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.availability import OWN_SPACE
from perdura.abi.tool.communication_message import CommunicationMessageHandle
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.specification import ModuleTier
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.plugins.builtin.context.docs import (
    CONTEXT_SEARCH_TAUGHT_PASSAGES,
    WORKSPACE_TAUGHT_PASSAGES,
    get_agent_module_docs,
    get_module_shape_docs,
    get_workspace_module_docs,
)
from perdura.plugins.builtin.context.execution_provider import ContextExecutionProvider
from perdura.plugins.builtin.context.instance_administration import (
    InstanceConfigurePluginTool,
    InstanceDeleteSecretTool,
    InstanceDisablePluginTool,
    InstanceEnablePluginTool,
    InstanceWriteSettingTool,
)
from perdura.plugins.builtin.context.tools import (
    AgentCreateTool,
    WorkspaceListTool,
    WorkspaceOpenTool,
)
from perdura.plugins.builtin.context.workspace_management import (
    WorkspaceConfigurePluginTool,
    WorkspaceConfigureTool,
    WorkspaceDeleteSecretTool,
    WorkspaceDisablePluginTool,
    WorkspaceEnablePluginTool,
    WorkspaceSecretsTool,
    WorkspaceSettingsSchemaTool,
    WorkspaceSettingsTool,
    WorkspaceStoreSecretTool,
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
    register_builtin_tool_module(
        ctx,
        "agents",
        tools=(AgentCreateTool,),
        handles=(AgentHandle,),
        module_shape_docs=get_module_shape_docs(),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_context_execution_provider"
                ),
                ContextExecutionProvider.operation_declarations(),
            ),
        ),
        module_docs=get_agent_module_docs(),
        tier=ModuleTier.STANDARD,
        taught_passages=CONTEXT_SEARCH_TAUGHT_PASSAGES,
    )
    register_builtin_tool_module(
        ctx,
        "workspace",
        tools=(WorkspaceOpenTool, WorkspaceListTool),
        handles=(),
        module_docs=get_workspace_module_docs(),
        taught_passages=WORKSPACE_TAUGHT_PASSAGES,
        tier=ModuleTier.STANDARD,
    )

    register_builtin_tool_module(
        ctx,
        "workspace.settings",
        taught_passages=(
            TaughtPassage(
                module="workspace.settings",
                passage=" and configure local preferences",
                availability=OWN_SPACE,
            ),
        ),
        tools=(
            WorkspaceSettingsSchemaTool,
            WorkspaceSettingsTool,
            WorkspaceConfigureTool,
        ),
        handles=(),
        parent_module_name="workspace",
        module_docs=ModuleDocs(
            prompt_summary="Read effective execution settings and configure local preferences.",
            info_doc=(
                "Read effective execution settings and configure local preferences. "
                "Local settings, Plugin bindings, secret references and configuration "
                "entries resolve through the Context's ancestry, nearest declaration "
                "first; Instance administration is separate and is not an inherited "
                "floor. A Context keeps its declarations after an execution ends, and "
                "a reference does not inherit policy or grant access to another "
                "Context's files or memory."
            ),
        ),
        tier=ModuleTier.STANDARD,
    )

    # The plugin Plugin owns workspace.plugins' documentation; these are the
    # module's binding calls.
    register_builtin_tool_module(
        ctx,
        "workspace.plugins",
        tools=(
            WorkspaceEnablePluginTool,
            WorkspaceConfigurePluginTool,
            WorkspaceDisablePluginTool,
        ),
        handles=(),
    )

    register_builtin_tool_module(
        ctx,
        "workspace.secrets",
        taught_passages=(
            TaughtPassage(
                module="workspace.secrets",
                passage=", or store values already held and delete them",
                availability=OWN_SPACE,
            ),
        ),
        tools=(
            WorkspaceSecretsTool,
            WorkspaceStoreSecretTool,
            WorkspaceDeleteSecretTool,
        ),
        handles=(),
        parent_module_name="workspace",
        module_docs=ModuleDocs(
            prompt_summary="List opaque secret references, or store values already held and delete them; plaintext is never returned.",
            info_doc="List opaque secret references, or store values already held and delete them; plaintext is never returned.",
        ),
        tier=ModuleTier.STANDARD,
    )

    # Personal's instance scope; a workspace Agent keeps its own space.
    register_builtin_tool_module(
        ctx,
        "instance",
        tools=(),
        handles=(),
        module_docs=ModuleDocs(
            prompt_summary="Change the instance as the person does: its secrets, Plugins and settings.",
            info_doc=(
                "Personal changes the instance as the person does. Each change asks the "
                "person on a card that names it exactly; only their answer makes it, and "
                "a denied card changes nothing. Workspaces inherit Instance Plugins and "
                "settings unless they state their own."
            ),
        ),
        tier=ModuleTier.STANDARD,
    )
    register_builtin_tool_module(
        ctx,
        "instance.secrets",
        tools=(InstanceDeleteSecretTool,),
        handles=(),
        parent_module_name="instance",
        module_docs=ModuleDocs(
            prompt_summary="Delete a secret the instance stores.",
            info_doc="Delete a secret the instance stores, such as a provider key.",
        ),
    )
    register_builtin_tool_module(
        ctx,
        "instance.plugins",
        tools=(
            InstanceEnablePluginTool,
            InstanceDisablePluginTool,
            InstanceConfigurePluginTool,
        ),
        handles=(),
        parent_module_name="instance",
        module_docs=ModuleDocs(
            prompt_summary="Enable, configure, disable and remove Plugins for the whole instance.",
            info_doc=(
                "Enable, configure, disable and remove Plugins for the whole instance. "
                "workspace.plugins.install and install_remote add a package to the "
                "shared catalog; enable makes it available to every workspace."
            ),
        ),
    )
    register_builtin_tool_module(
        ctx,
        "instance.settings",
        tools=(InstanceWriteSettingTool,),
        handles=(),
        parent_module_name="instance",
        module_docs=ModuleDocs(
            prompt_summary="Write the instance settings every workspace inherits.",
            info_doc="Write the instance settings every workspace inherits; workspace.settings.read() shows the values in effect.",
        ),
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("tool-context"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("tool-context"), admit=COMMUNICATION_SEND_TOOL_RESULT_ADMIT
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
