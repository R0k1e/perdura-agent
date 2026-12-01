"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.events.execution_provider import EventExecutionProvider


def build_event_execution_provider(ctx: PluginRuntimeContext) -> EventExecutionProvider:
    del ctx
    return EventExecutionProvider()
