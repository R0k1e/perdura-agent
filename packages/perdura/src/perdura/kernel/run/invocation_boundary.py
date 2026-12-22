"""Derive whether a Step is an invocation boundary, and its facts.

Read from committed state alone, so the Step's first rendering and every
later re-rendering of it agree: the Step before it in the conversation is
`state.steps[seq - 1]`, and the boundary is a property of that order.
"""

from __future__ import annotations

from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.metadata_commands import (
    CONTEXT_METADATA_CHANGED,
    ContextMetadataChanged,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.kernel.execution.invocation_boundary import (
    InvocationBoundary,
    InvocationTrigger,
    InvocationTriggerKind,
)
from perdura.kernel.execution.operation_history_index import recorded_model_id
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection


def invocation_boundary(
    state: ContextState, step: StepProjection, run: RunRecord
) -> InvocationBoundary | None:
    """The boundary facts of `step`, or None when the conversation's previous
    Step belongs to the same Run."""

    position = int(step.seq)
    previous = state.steps[position - 1] if position > 0 else None
    if previous is not None and previous.run_id == step.run_id:
        return None
    model = run.effective_model_id
    previous_model = (
        None if previous is None else _known_model(state.run(previous.run_id))
    )
    changed = (
        model is not None and previous_model is not None and model != previous_model
    )
    return InvocationBoundary(
        trigger=invocation_trigger(state, run),
        model=model if changed else None,
        previous_model=previous_model if changed else None,
        revised_instructions=_revised_instructions(state, run),
    )


def previous_conversation_model(state: ContextState) -> str | None:
    """The latest committed model turn in this Context, including legacy Steps.

    Each execution representation keeps its own ordered facts. A native turn
    and a legacy Step from different Runs are ordered by the committed Run
    position, not by wall-clock time or a read of historical prompts.
    """
    previous_step = state.steps[-1] if state.steps else None
    previous_turn = state.code_runs.turns[-1] if state.code_runs.turns else None
    if previous_turn is None:
        return (
            None
            if previous_step is None
            else _retained_step_model(state, previous_step)
        )
    if previous_turn.run_id is None:
        # A native Inference has no Run; every retained Step came before it.
        return previous_turn.model_id
    if previous_step is not None:
        step_position = state.run_position(previous_step.run_id)
        turn_position = state.run_position(previous_turn.run_id)
        if step_position is None or turn_position is None:
            raise ValueError("Conversation model evidence names an absent Run")
        if step_position > turn_position:
            return _retained_step_model(state, previous_step)
    return previous_turn.model_id or _retained_model(state.run(previous_turn.run_id))


def _retained_step_model(state: ContextState, step: StepProjection) -> str | None:
    # The latest Step's indexed inference request records the selected model
    # even when the former Run's default configuration is still unread.
    decision = state.operations.decision_of(step.step_id)
    if decision is not None:
        model = recorded_model_id(decision)
        if model is not None:
            return model
    return _retained_model(state.run(step.run_id))


def _retained_model(run: RunRecord) -> str | None:
    # The native prompt uses what is already in the Context snapshot. An old
    # Run with no recorded driver model and an unread configuration provides
    # no current model evidence.
    if run.driver.model_id is None and isinstance(
        run.configuration, UnreadRunConfiguration
    ):
        return None
    return _known_model(run)


def _known_model(run: RunRecord) -> str | None:
    """The model a Run ran on, None when the only record of it is lost."""

    if run.driver.model_id is None and (
        isinstance(run.configuration, UnreadRunConfiguration) and run.configuration.lost
    ):
        return None
    return run.effective_model_id


def _revised_instructions(state: ContextState, run: RunRecord) -> str | None:
    """The revised instructions when their revision woke `run`."""

    wake = run.invocation.wake_message_id
    if wake is None:
        return None
    frame = next(
        (frame for frame in state.inbox.frames if frame.message_id == wake), None
    )
    if frame is None or frame.meta.name != CONTEXT_METADATA_CHANGED:
        return None
    revision = ContextMetadataChanged.model_validate(frame.payload)
    if revision.previous_instructions is None:
        return None
    return state.record.instructions


def invocation_trigger(state: ContextState, run: RunRecord) -> InvocationTrigger:
    """What admitted `run`: its one admitted origin, else its caller."""

    invocation = run.invocation
    if invocation.communication_origin is not None:
        return InvocationTrigger(
            kind=InvocationTriggerKind.MESSAGE,
            message_id=invocation.communication_origin.message_id,
        )
    if invocation.wake_message_id is not None:
        frame = next(
            (
                frame
                for frame in state.inbox.frames
                if frame.message_id == invocation.wake_message_id
            ),
            None,
        )
        if frame is not None and frame.meta.name == EVENT_FIRED:
            fired = EventFired.model_validate(frame.payload)
            return InvocationTrigger(
                kind=InvocationTriggerKind.EVENT,
                message_id=invocation.wake_message_id,
                subscription_id=fired.subscription_id,
                event_source=fired.source.kind,
            )
        if invocation.wake_message_id in {
            state.record.opened_message_id,
            state.record.creation_message_id,
        }:
            # An Agent's opening without an external creation message is its
            # parent's call.
            parent = state.record.parent_context_id
            return (
                InvocationTrigger(
                    kind=InvocationTriggerKind.CALL,
                    source_context_id=parent,
                    message_id=invocation.wake_message_id,
                )
                if parent is not None and state.record.creation_message_id is None
                else InvocationTrigger(
                    kind=InvocationTriggerKind.CALLER,
                    message_id=invocation.wake_message_id,
                )
            )
        return InvocationTrigger(
            kind=InvocationTriggerKind.WAKE, message_id=invocation.wake_message_id
        )
    return InvocationTrigger(kind=InvocationTriggerKind.CALLER)


__all__ = ["invocation_boundary", "invocation_trigger", "previous_conversation_model"]
