"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.context.execution_provider import ContextExecutionProvider


def build_context_execution_provider(
    ctx: PluginRuntimeContext,
) -> ContextExecutionProvider:
    del ctx
    return ContextExecutionProvider()
