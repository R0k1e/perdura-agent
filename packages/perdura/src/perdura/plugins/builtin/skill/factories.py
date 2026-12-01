"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.skill.execution_provider import SkillExecutionProvider


def build_skill_execution_provider(ctx: PluginRuntimeContext) -> SkillExecutionProvider:
    del ctx
    return SkillExecutionProvider()
