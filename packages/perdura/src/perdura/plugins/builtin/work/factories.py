"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.work.execution_provider import WorkExecutionProvider


def build_work_execution_provider(ctx: PluginRuntimeContext) -> WorkExecutionProvider:
    del ctx
    return WorkExecutionProvider()
