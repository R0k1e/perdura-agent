"""Declare provider metadata and its package-local runtime factory."""

from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import PluginProviderSurfaceDocument
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.plugins.builtin.openai_codex_provider.metadata import METADATA


def register(ctx: PluginContext) -> None:
    ctx.declare_provider_surface(
        PluginProviderSurfaceDocument(
            factory=PluginCallableReference(
                module="factories", attribute="build_provider"
            ),
            metadata=METADATA,
        )
    )
