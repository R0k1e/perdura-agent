"""The hooks Plugins run before and after a tool call of code."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import anyio
from loguru import logger
from perdura.abi.execution.sandbox import SyscallHandlerStepAbort
from perdura.abi.execution.syscall import (
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
)
from perdura.abi.execution.syscall_budget import HOOK_TIMEOUT_SECONDS
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.json import JsonObject
from perdura.abi.plugin.hooks import (
    HookInput,
    HookPhase,
    HookRefusal,
    HookRegistry,
    HookResult,
    SelectedHook,
    ToolPostUseHookInput,
    ToolPreUseHookInput,
)
from perdura.primitive.identities import ContextId, OperationId


class ToolPostUseHookContractViolation(SyscallHandlerStepAbort):
    """A tool.post_use hook refused a call whose outcome is already committed."""


@dataclass
class ToolCallHooks:
    """The hooks one tool call selected, and the facts they receive."""

    pre_use: tuple[SelectedHook, ...]
    post_use: tuple[SelectedHook, ...]
    context_id: ContextId
    operation_id: OperationId
    code_run_id: str
    tool_name: str
    args: JsonObject
    timeout_seconds: float = HOOK_TIMEOUT_SECONDS
    _refused: bool = field(default=False, init=False)

    async def _run(self, entry: SelectedHook, hook_input: HookInput) -> HookResult:
        try:
            with anyio.move_on_after(self.timeout_seconds) as scope:
                result = await entry.hook.run(hook_input)
        except Exception as error:
            self._note_error(entry, hook_input, "exception", type(error).__name__)
            return HookResult()
        if scope.cancelled_caught:
            self._note_error(entry, hook_input, "timeout", None)
            return HookResult()
        return result

    async def before(self) -> HookRefusal | None:
        """Run the pre-use hooks; the first refusal ends the call unstarted."""

        for entry in self.pre_use:
            result = await self._run(
                entry,
                ToolPreUseHookInput(
                    phase=HookPhase.TOOL_PRE_USE,
                    context_id=self.context_id,
                    run_id=None,
                    step_id=None,
                    step_seq=None,
                    code_run_id=self.code_run_id,
                    tool_name=self.tool_name,
                    args=self.args,
                ),
            )
            if result.refusal is not None:
                self._refused = True
                return result.refusal
        return None

    async def after(self, outcome: RecordedSyscallOutcome) -> None:
        """Run the post-use hooks on the answer to a call that was let through."""

        if self._refused:
            return
        succeeded = isinstance(outcome, RecordedSyscallSuccess)
        for entry in self.post_use:
            result = await self._run(
                entry,
                ToolPostUseHookInput(
                    phase=HookPhase.TOOL_POST_USE,
                    context_id=self.context_id,
                    run_id=None,
                    step_id=None,
                    step_seq=None,
                    code_run_id=self.code_run_id,
                    tool_name=self.tool_name,
                    ok=succeeded,
                    result=(
                        outcome.result.model_dump(mode="json")
                        if isinstance(outcome, RecordedSyscallSuccess)
                        else outcome.error.model_dump(mode="json")
                    ),
                ),
            )
            if (refusal := result.refusal) is not None:
                raise ToolPostUseHookContractViolation(
                    "A tool.post_use hook refused a call whose outcome is already "
                    "committed; a post-use verdict cannot change it; "
                    f"plugin={entry.plugin!r} hook={entry.hook.name!r} "
                    f"tool_name={self.tool_name!r} "
                    f"operation_id={self.operation_id!r} "
                    f"recorded_ok={succeeded!r} "
                    f"refusal_code={str(refusal.code)!r} "
                    f"refusal_summary={refusal.summary!r}",
                    reply=SandboxSyscallReply(
                        operation_id=self.operation_id, outcome=outcome
                    ),
                )

    def _note_error(
        self,
        entry: SelectedHook,
        hook_input: HookInput,
        reason: str,
        exception_type: str | None,
    ) -> None:
        logger.bind(
            event="plugin.hook_error",
            plugin=entry.plugin,
            hook=entry.hook.name,
            phase=hook_input.phase.value,
            tool_name=self.tool_name,
            context_id=str(self.context_id),
            run_id=None,
            step_id=None,
            code_run_id=self.code_run_id,
            operation_id=str(self.operation_id),
            reason=reason,
            exception_type=exception_type,
        ).error(
            "Plugin hook error | event=plugin.hook_error plugin={} hook={} phase={} "
            "reason={} exception_type={}",
            entry.plugin,
            entry.hook.name,
            hook_input.phase.value,
            reason,
            exception_type,
        )


async def select_hooks(
    registry: HookRegistry,
    request: SandboxSyscallRequest,
    *,
    context_id: ContextId,
    code_run_id: Callable[[], Awaitable[str]],
) -> ToolCallHooks | None:
    """The hooks of one call; None for a call no tool made or no hook watches.

    The tool-outcome boundary reports a use that already happened: a pre-use
    verdict would arrive after the effect, and a post-use hook would run twice.
    """

    tool_name = request.tool_name
    if tool_name is None or request.name == TOOL_OUTCOME_SYSCALL:
        return None
    pre_use = registry.hooks_for(HookPhase.TOOL_PRE_USE, tool_name)
    post_use = registry.hooks_for(HookPhase.TOOL_POST_USE, tool_name)
    if not pre_use and not post_use:
        return None
    if not isinstance(request.arguments, dict):
        raise ValueError(
            "A hooked tool call must carry JSON object arguments; "
            f"tool_name={tool_name!r} operation_id={request.operation_id!r}"
        )
    return ToolCallHooks(
        pre_use=pre_use,
        post_use=post_use,
        context_id=context_id,
        operation_id=request.operation_id,
        code_run_id=await code_run_id(),
        tool_name=tool_name,
        args=request.arguments,
    )


__all__ = ["ToolCallHooks", "ToolPostUseHookContractViolation", "select_hooks"]
