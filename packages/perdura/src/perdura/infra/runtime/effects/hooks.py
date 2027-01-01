"""The hooks Plugins run before and after a tool call of code."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

import anyio
from loguru import logger
from perdura.abi.execution.sandbox import SyscallHandlerStepAbort
from perdura.abi.execution.syscall import (
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallErrorCode,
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
from perdura.abi.tool.released_call import ReleasedCall
from perdura.kernel.context.code_run_state import CodeRunRecord, code_run_submitter
from perdura.primitive.identities import ContextId, OperationId, StepId


class ToolPostUseHookContractViolation(SyscallHandlerStepAbort):
    """A tool.post_use hook refused a call whose outcome is already committed."""


@dataclass(frozen=True)
class NamedHook:
    """One selected hook, and the name of the call it was selected by."""

    selected: SelectedHook
    tool_name: str


@dataclass
class ToolCallHooks:
    """The hooks one tool call selected, and the facts they receive."""

    pre_use: tuple[NamedHook, ...]
    post_use: tuple[NamedHook, ...]
    context_id: ContextId
    operation_id: OperationId
    code: CodeRunRecord
    arguments: Mapping[str, JsonObject]
    """What the call carries, by the name a hook knows it under."""
    timeout_seconds: float = HOOK_TIMEOUT_SECONDS
    _refused: bool = field(default=False, init=False)

    async def _run(self, named: NamedHook, hook_input: HookInput) -> HookResult:
        entry = named.selected
        try:
            with anyio.move_on_after(self.timeout_seconds) as scope:
                result = await entry.hook.run(hook_input)
        except Exception as error:
            self._note_error(entry, hook_input, "exception", type(error).__name__)
            failure = "failed"
        else:
            if not scope.cancel_called:
                return result
            self._note_error(entry, hook_input, "timeout", None)
            failure = "timed out"
        if hook_input.phase is HookPhase.TOOL_POST_USE:
            return HookResult()
        return HookResult(
            refusal=HookRefusal(
                code=SyscallErrorCode("pre_use_hook_failed"),
                summary=f"A plugin check {failure} before the tool could run.",
                details={"plugin": entry.plugin, "hook": entry.hook.name},
            )
        )

    async def before(self) -> HookRefusal | None:
        """Run the pre-use hooks; the first refusal ends the call unstarted."""

        for named in self.pre_use:
            result = await self._run(
                named,
                ToolPreUseHookInput(
                    phase=HookPhase.TOOL_PRE_USE,
                    context_id=self.context_id,
                    run_id=code_run_submitter(self.code),
                    step_id=StepId(str(self.code.code_run_id)),
                    step_seq=self.code.seq,
                    tool_name=named.tool_name,
                    args=self.arguments[named.tool_name],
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
        for named in self.post_use:
            result = await self._run(
                named,
                ToolPostUseHookInput(
                    phase=HookPhase.TOOL_POST_USE,
                    context_id=self.context_id,
                    run_id=code_run_submitter(self.code),
                    step_id=StepId(str(self.code.code_run_id)),
                    step_seq=self.code.seq,
                    tool_name=named.tool_name,
                    ok=succeeded,
                    result=(
                        outcome.result.model_dump(mode="json")
                        if isinstance(outcome, RecordedSyscallSuccess)
                        else outcome.error.model_dump(mode="json")
                    ),
                ),
            )
            if (refusal := result.refusal) is not None:
                entry = named.selected
                raise ToolPostUseHookContractViolation(
                    "A tool.post_use hook refused a call whose outcome is already "
                    "committed; a post-use verdict cannot change it; "
                    f"plugin={entry.plugin!r} hook={entry.hook.name!r} "
                    f"tool_name={named.tool_name!r} "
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
            tool_name=hook_input.tool_name,
            context_id=str(self.context_id),
            run_id=None,
            step_id=None,
            code_run_id=str(self.code.code_run_id),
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


def _selected(
    registry: HookRegistry, phase: HookPhase, names: tuple[str, ...]
) -> tuple[NamedHook, ...]:
    """Each hook of one phase once, with the first of these names it selects."""

    found: dict[tuple[str, str], NamedHook] = {}
    for name in names:
        for entry in registry.hooks_for(phase, name):
            found.setdefault((entry.plugin, entry.hook.name), NamedHook(entry, name))
    return tuple(found[key] for key in sorted(found))


async def select_hooks(
    registry: HookRegistry,
    request: SandboxSyscallRequest,
    *,
    context_id: ContextId,
    running_code: Callable[[], Awaitable[CodeRunRecord]],
    released_call: Callable[[str, str], ReleasedCall | None],
) -> ToolCallHooks | None:
    """The hooks of one call; None for a call no tool made or no hook watches.

    A hook that selects by a released name is run under that name, one that
    selects every Tool under the closest released name the call has. The
    tool-outcome boundary reports a use that already happened: a pre-use
    verdict would arrive after the effect, and a post-use hook would run twice.
    """

    present = request.tool_name
    released = {
        name: None if present is None else released_call(present, name)
        for name in request.released_names
    }
    names = tuple(released)
    if present is not None and not any(
        call is not None and call.present_name_was_another_call
        for call in released.values()
    ):
        names = tuple(dict.fromkeys((*names, present)))
    if not names or request.name == TOOL_OUTCOME_SYSCALL:
        return None
    pre_use = _selected(registry, HookPhase.TOOL_PRE_USE, names)
    post_use = _selected(registry, HookPhase.TOOL_POST_USE, names)
    if not pre_use and not post_use:
        return None
    if not isinstance(request.arguments, dict):
        raise ValueError(
            "A hooked tool call must carry JSON object arguments; "
            f"tool_name={names[-1]!r} operation_id={request.operation_id!r}"
        )
    given = request.arguments
    arguments: dict[str, JsonObject] = {}
    for name in names:
        call = released.get(name)
        arguments[name] = given if call is None else call.arguments(given)
    return ToolCallHooks(
        pre_use=pre_use,
        post_use=post_use,
        context_id=context_id,
        operation_id=request.operation_id,
        code=await running_code(),
        arguments=arguments,
    )


__all__ = ["ToolCallHooks", "ToolPostUseHookContractViolation", "select_hooks"]
