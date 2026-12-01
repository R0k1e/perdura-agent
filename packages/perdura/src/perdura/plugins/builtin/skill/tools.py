"""Public Skill Agent tools."""

from __future__ import annotations

from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.registration import builtin_tool
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from pydantic import TypeAdapter

_SKILL_LIST = TypeAdapter(list[JsonObject])


def _execution(operation: str) -> CallableExecutionSpec:
    return CallableExecutionSpec(
        kind=CallableExecutionKind.KERNEL_CALL,
        kernel_ops=frozenset({operation}),
    )


async def _receipt(
    ctx: ISandboxCtx, operation: str, arguments: JsonObject
) -> JsonObject:
    result = await ctx.sys_call(operation, arguments)
    if not isinstance(result, dict):
        raise ValueError(
            "Skill operation expected an object receipt; "
            f"operation={operation!r} result_type={type(result).__qualname__!r}"
        )
    return result


@builtin_tool(module="skill")
class SkillListTool(Tool):
    contract = tool_contract(
        name="list",
        execution=_execution("skill_list"),
        description="List every effective Skill for this Task, active or inactive.",
        signature="await skill.list() -> list[SkillRowDict]",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self) -> list[JsonObject]:
        return _SKILL_LIST.validate_python(await self._ctx.sys_call("skill_list", {}))


@builtin_tool(module="skill")
class SkillActivateTool(Tool):
    contract = tool_contract(
        name="activate",
        execution=_execution("skill_activate"),
        description=(
            "Add the exact Skill's complete SKILL.md text to [Instructions] from the next Step, including later full views; let this Step's code finish and the next Step follows at once. Read it before following its procedure. Activation changes instructions only; it grants no permission and blocks no tool call."
        ),
        signature="await skill.activate(name: str) -> SkillActivationResultDict",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, name: str) -> JsonObject:
        return await _receipt(self._ctx, "skill_activate", {"name": name})


@builtin_tool(module="skill")
class SkillDeactivateTool(Tool):
    contract = tool_contract(
        name="deactivate",
        execution=_execution("skill_deactivate"),
        description=(
            "Remove this Skill's SKILL.md text from [Instructions] in the next Step; an already inactive effective Skill stays inactive."
        ),
        signature="await skill.deactivate(name: str) -> SkillDeactivationResultDict",
        # DISCLOSURE-RULES-001 V3: skill's flow owns no chain, Skill, or
        # info-first instruction, so its interior stays visible with
        # list/activate.
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, name: str) -> JsonObject:
        return await _receipt(self._ctx, "skill_deactivate", {"name": name})


__all__ = ["SkillActivateTool", "SkillDeactivateTool", "SkillListTool"]
