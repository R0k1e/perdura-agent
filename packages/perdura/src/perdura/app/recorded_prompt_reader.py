"""Resolve one Step's recorded prompt from current Context records.

This is the sole app-level cold path. Recovery never calls it.
"""

from __future__ import annotations

from functools import partial
from typing import Protocol

from anyio import to_thread
from perdura.abi.execution.syscall import OperationRecord, StepOperationOrigin
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.agent_prompt_segments import RetainedDefinitionSegment
from perdura.kernel.syscall.recorded_prompt import (
    assemble_recorded_prompt,
)
from perdura.primitive.identities import ContextId, StepId


class RecordedPromptReadPort(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...


def _origin_step_id(operation: OperationRecord) -> StepId | None:
    return (
        operation.origin.step_id
        if isinstance(operation.origin, StepOperationOrigin)
        else None
    )


async def recorded_prompt_snapshot(
    runtime: RecordedPromptReadPort,
    context_id: ContextId,
    operation: OperationRecord | None,
    *,
    captured_state: ContextState | None = None,
) -> AgentPromptSnapshot | None:
    """The prompt one decision operation recorded, or None."""

    if operation is None:
        return None
    step_id = _origin_step_id(operation)
    if step_id is None:
        return None
    state = (
        await runtime.snapshot(context_id) if captured_state is None else captured_state
    )
    return await to_thread.run_sync(partial(assemble_recorded_prompt, step_id, state))


async def recorded_prompt_definition_segment(
    runtime: RecordedPromptReadPort,
    context_id: ContextId,
    operation: OperationRecord | None,
) -> RetainedDefinitionSegment | None:
    """The static front one Step sent."""

    if operation is None:
        return None
    step_id = _origin_step_id(operation)
    if step_id is None:
        return None
    state = await runtime.snapshot(context_id)
    record = state.step_prompts.get(step_id)
    if record is not None:
        held = state.prompt_definitions.get(record.definition_digest)
        if held is not None:
            return held
    return None


__all__ = [
    "recorded_prompt_definition_segment",
    "recorded_prompt_snapshot",
]
