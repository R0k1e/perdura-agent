"""Unified LLM-Wiki plugin scaffold."""

from __future__ import annotations

from perdura.abi.plugin.configuration import PluginConfigEditorKind
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginConfigProviderDocument,
    PluginConfigSurfaceDocument,
    PluginMemorySurfaceDocument,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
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
