"""The model the conversation's latest committed turn ran on."""

from __future__ import annotations

from perdura.kernel.context.state import ContextState
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.kernel.execution.operation_history_index import recorded_model_id
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id, run_position
from perdura.kernel.legacy.steps import StepProjection
from perdura.kernel.run.models import RunRecord


def previous_conversation_model(state: ContextState) -> str | None:
    """The latest committed model turn in this Context, including retained Steps.

    Each execution representation keeps its own ordered facts. A native turn
    and a retained Step from different Runs are ordered by the committed Run
    position, not by wall-clock time or a read of historical prompts.
    """
    previous_step = (
        legacy_steps.retained_steps(state)[-1]
        if legacy_steps.retained_steps(state)
        else None
    )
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
        step_position = run_position(state, previous_step.run_id)
        turn_position = run_position(state, previous_turn.run_id)
        if step_position is None or turn_position is None:
            raise ValueError("Conversation model evidence names an absent Run")
        if step_position > turn_position:
            return _retained_step_model(state, previous_step)
    return previous_turn.model_id or _retained_model(
        run_by_id(state, previous_turn.run_id)
    )


def _retained_step_model(state: ContextState, step: StepProjection) -> str | None:
    # The latest Step's indexed inference request records the selected model
    # even when the former Run's default configuration is still unread.
    decision = state.operations.decision_of(step.step_id)
    if decision is not None:
        model = recorded_model_id(decision)
        if model is not None:
            return model
    return _retained_model(run_by_id(state, step.run_id))


def _retained_model(run: RunRecord) -> str | None:
    # The native prompt uses what is already in the Context snapshot. An old
    # Run with no recorded driver model and an unread configuration provides
    # no current model evidence; neither does one whose record of it is lost.
    if run.driver.model_id is None and isinstance(
        run.configuration, UnreadRunConfiguration
    ):
        return None
    return run.effective_model_id


__all__ = ["previous_conversation_model"]
