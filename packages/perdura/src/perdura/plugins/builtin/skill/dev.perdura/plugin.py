"""Built-in Skill Agent module plugin."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import kernel_registrar_document
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.specification import ModuleTier
from perdura.plugins.builtin.skill.docs import get_module_docs, get_module_shape_docs
from perdura.plugins.builtin.skill.execution_provider import SkillExecutionProvider
from perdura.plugins.builtin.skill.tools import (
    SkillActivateTool,
    SkillDeactivateTool,
    SkillListTool,
)
from perdura.plugins.tool._module_plugin import (
    register_builtin_tool_module,
)


def register(ctx: PluginContext) -> None:
    register_builtin_tool_module(
        ctx,
        "skill",
        tools=(SkillListTool, SkillActivateTool, SkillDeactivateTool),
        module_docs=get_module_docs(),
        tier=ModuleTier.STANDARD,
        module_shape_docs=get_module_shape_docs(),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_skill_execution_provider"
                ),
                SkillExecutionProvider.operation_declarations(),
            ),
        ),
    )
