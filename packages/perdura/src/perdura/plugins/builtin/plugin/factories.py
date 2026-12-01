"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.plugin.execution_provider import PluginExecutionProvider


def build_plugin_execution_provider(
    ctx: PluginRuntimeContext,
) -> PluginExecutionProvider:
    del ctx
    return PluginExecutionProvider()
