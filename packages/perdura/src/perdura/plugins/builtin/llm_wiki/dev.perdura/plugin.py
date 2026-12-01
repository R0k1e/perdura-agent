"""Unified LLM-Wiki plugin scaffold."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.configuration import PluginConfigEditorKind
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginConfigProviderDocument,
    PluginConfigSurfaceDocument,
    PluginMemorySurfaceDocument,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.plugins.builtin.llm_wiki.memory_search_guide import (
    declare_memory_search_guide_surface,
)
from perdura.plugins.builtin.llm_wiki.store import LLMWikiStore
from perdura.plugins.builtin.llm_wiki.tools import register_tool_surface


def register(ctx: PluginContext) -> None:
    """Register both memory and tool surfaces from one plugin package."""

    # The registered declaration only: it names the memory product this package
    # contributes and is never bound to a Job. Job admission binds a runtime of
    # its own from this one, and every reader takes the bound instance from there.
    ctx.declare_memory_surface(
        PluginMemorySurfaceDocument(
            factory=PluginCallableReference(
                module="factories", attribute="build_memory_provider"
            ),
            name="llm-wiki",
            injection_rule=LLMWikiStore.injection_rule_text,
        )
    )
    ctx.declare_plugin_config_surface(
        PluginConfigSurfaceDocument(
            config_providers=(
                PluginConfigProviderDocument(
                    factory=PluginCallableReference(
                        module="factories", attribute="build_config_provider"
                    ),
                    editor_kind=PluginConfigEditorKind.GENERIC,
                ),
            ),
        )
    )
    register_tool_surface(ctx)
    declare_memory_search_guide_surface(ctx)


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("llm-wiki"), scope=MessageScope.CONTEXT
)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (_MESSAGE_DEFINITION_0,)
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("llm-wiki")
)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)
