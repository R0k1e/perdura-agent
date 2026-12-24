"""A Context's retained conversation, and the prefix of it a Run may compact.

The transcript is derived from committed Step facts rather than stored, so the
two readers that need it -- the directive builder, which sends it, and the
continuation builder, which decides whether it has outgrown the budget -- have
to agree exactly. They agree by reading it here.

A conversation that has already compacted its transcript keeps the summary and
the cursor in its lineage's `CodeHistoryState`; the turns at or before that cursor are
not assembled at all, which is what makes them unrecoverable to the Agent
rather than merely unrendered (RETRIEVAL-001).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.plugin.provider import ModelCompletion
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
)
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.execution.step_prompt_record import (
    StepPromptRecord,
    recorded_state_for_prompt,
)
from perdura.kernel.legacy import steps as legacy_steps

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState
from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.execution.step_interruption import InterruptedInboxDisposition
from perdura.kernel.run.projections import StepProjection
from pydantic import ValidationError


def run_generation_turns(
    state: ContextState,
    *,
    prior_steps: tuple[StepProjection, ...],
    history: CodeHistoryState,
) -> tuple[AgentGenerationTurn, ...]:
    """The ordered turns this Task's next prompt may retain."""

    turns: list[AgentGenerationTurn] = []
    for step in prior_steps:
        if step.mode is StepMode.COMPRESSION and (
            step.terminal is None or step.terminal.kind is not StepTerminalKind.FAILED
        ):
            continue
        if _summarized_away(step, history):
            continue
        if _requeued_after_interruption(step):
            # Interrupted-Step recovery already decided this Step's code
            # never began: its
            # inbox was requeued rather than retained, which is exactly the
            # case of a decision that may have committed -- even succeeded --
            # without the Step's code ever running. Reading that already
            # published disposition, rather than re-deriving "code began"
            # here, keeps this skip from being a second authority.
            continue
        operation = state.operations.decision_of(step.step_id)
        if operation is None:
            # A prior terminal Step can legitimately have recorded no
            # inference -- e.g. its sandbox died before the decision request
            # committed and the runtime restarted the Task. It contributed no
            # turn, exactly like a recorded operation with no prompt record.
            continue
        prompt = legacy_steps.step_prompt(state, step.step_id)
        if prompt is None:
            continue
        turns.append(_generation_turn(step, operation, prompt))
    return tuple(turns)


def _generation_turn(
    step: StepProjection,
    operation: OperationRecord,
    prompt: StepPromptRecord,
) -> AgentGenerationTurn:
    """One retained turn from a committed Step.

    A failed Compression Step's recorded mailbox is the compaction request.
    Later ordinary turns keep that Step's failure fact, its recorded call and
    its recorded state segment. The next Step diffs against the immediately
    previous turn's segment, so dropping the segment stops the run. The
    prompt record stays the complete audit copy.
    """

    completion = _recorded_completion(operation)
    state = recorded_state_for_prompt(prompt)
    if step.mode is StepMode.COMPRESSION:
        error = None if step.terminal is None else step.terminal.error
        return AgentGenerationTurn(
            step_id=step.step_id,
            step_index=step.seq,
            mailbox_content="" if error is None else error.agent_sentence,
            completion=completion,
            state=state,
            definition=None,
        )
    turn = prompt.turn
    return AgentGenerationTurn(
        step_id=step.step_id,
        step_index=step.seq,
        mailbox_content=turn.mailbox_content,
        mailbox_media=turn.mailbox_media,
        mailbox_segments=turn.mailbox_segments,
        observations_content=turn.observations_content,
        observations_media=turn.observations_media,
        observation_segments=turn.observation_segments,
        observation_is_call_result=turn.observation_is_call_result,
        completion=completion,
        state=state,
        # The static front is the same 157 KB value for every turn of
        # a cycle and is never written to state. Only the assembly
        # that renders a Provider request needs it, and only for the
        # floor turn, so it resolves it from that Step's own request
        # Message instead (`resolve_retained_front`).
        definition=None,
    )


def _summarized_away(step: StepProjection, history: CodeHistoryState) -> bool:
    if (
        history.compacted_prefix_mode
        is not CompactablePrefixMode.RETAINED_TURNS_SUMMARY
    ):
        return False
    cursor = history.compacted_until_step_index
    return cursor is not None and step.seq <= cursor


def _requeued_after_interruption(step: StepProjection) -> bool:
    """True for a prior Step interrupted-recovery settled before its code ran.

    ``interruption.inbox_disposition`` is ``REQUEUED`` exactly when
    ``plan_interrupted_step_recovery`` found no operation beyond the Step's
    own decision -- the durable fact that its code never began, independent
    of whether that decision was ever requested, or even completed. A Step
    with a decision that did complete but whose code never ran is this case
    too; it must not be told apart from one with no decision at all.
    """

    terminal = step.terminal
    if terminal is None or terminal.interruption is None:
        return False
    return (
        terminal.interruption.inbox_disposition is InterruptedInboxDisposition.REQUEUED
    )


def _recorded_completion(operation: OperationRecord) -> ModelCompletion | None:
    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    try:
        return ModelCompletion.model_validate(operation.succeeded_result.value)
    except ValidationError as error:
        raise ValueError(
            "task_transcript: committed ModelCompletion is invalid; "
            f"operation_id={operation.operation_id!r} reason={error}"
        ) from error


__all__ = [
    "run_generation_turns",
]
