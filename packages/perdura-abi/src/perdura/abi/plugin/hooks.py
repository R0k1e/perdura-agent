"""Shared hook runtime value contracts."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Protocol, runtime_checkable

from perdura.abi.execution.syscall import SyscallErrorCode
from perdura.abi.json import JsonObject, JsonValue
from perdura.primitive.identities import ContextId, RunId, StepId
from pydantic import BaseModel, ConfigDict, Field


class HookPhase(StrEnum):
    TOOL_PRE_USE = "tool.pre_use"
    TOOL_POST_USE = "tool.post_use"


class HookRefusal(BaseModel, frozen=True):
    """The one verdict a hook can return, in the fields that record it."""

    code: SyscallErrorCode
    summary: str = Field(min_length=1)
    details: JsonValue = Field(default_factory=dict)


class HookResult(BaseModel, frozen=True):
    refusal: HookRefusal | None = None


class ToolPreUseHookInput(BaseModel, frozen=True):
    phase: Literal[HookPhase.TOOL_PRE_USE]
    context_id: ContextId
    # A Step's call names its Run and Step, a call of native code its CodeRun.
    run_id: RunId | None = None
    step_id: StepId | None = None
    step_seq: int | None = None
    code_run_id: str | None = None
    tool_name: str
    args: JsonObject = Field(default_factory=dict)
    payload: JsonObject = Field(default_factory=dict)


class ToolPostUseHookInput(BaseModel, frozen=True):
    phase: Literal[HookPhase.TOOL_POST_USE]
    context_id: ContextId
    # A Step's call names its Run and Step, a call of native code its CodeRun.
    run_id: RunId | None = None
    step_id: StepId | None = None
    step_seq: int | None = None
    code_run_id: str | None = None
    tool_name: str
    ok: bool
    result: JsonObject = Field(default_factory=dict)
    payload: JsonObject = Field(default_factory=dict)


HookInput = Annotated[
    ToolPreUseHookInput | ToolPostUseHookInput,
    Field(discriminator="phase"),
]


@runtime_checkable
class Hook(Protocol):
    @property
    def name(self) -> str: ...

    async def run(self, hook_input: HookInput, /) -> HookResult: ...


class SelectedHook(BaseModel):
    """One hook the registry selected, carrying the plugin it belongs to."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    plugin: str
    hook: Hook


@runtime_checkable
class HookRegistry(Protocol):
    def hooks_for(
        self,
        phase: HookPhase,
        tool_name: str | None = None,
    ) -> tuple[SelectedHook, ...]: ...
