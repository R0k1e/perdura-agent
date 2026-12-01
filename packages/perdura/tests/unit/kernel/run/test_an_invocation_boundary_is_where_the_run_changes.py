"""A Step is an invocation boundary exactly where the conversation changes Run.

The first Step of a Context's conversation, and every Step whose previous
Step in the conversation belongs to another Run, carries `[Invocation]`;
a Step that follows its own Run's Step carries none.
"""

from __future__ import annotations

from helpers.long_context_history import long_context
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.invocation_boundary import InvocationTriggerKind
from perdura.kernel.run.invocation_boundary import invocation_boundary
from perdura.primitive.identities import RunId


def _two_runs() -> ContextState:
    return long_context(runs=2, steps_per_run=2, messages_per_run=0).state


def _boundaries(state: ContextState) -> tuple[bool, ...]:
    return tuple(
        invocation_boundary(state, step, state.run(step.run_id)) is not None
        for step in state.steps
    )


def _with_model(state: ContextState, run_id: RunId, model_id: str) -> ContextState:
    runs = tuple(
        run.model_copy(
            update={"driver": LlmDriverSpec(model_id=model_id, description="")}
        )
        if run.invocation.run_id == run_id
        else run
        for run in state.runs
    )
    return state.model_copy(update={"runs": runs})


def test_the_first_step_of_each_run_is_a_boundary_and_no_other() -> None:
    assert _boundaries(_two_runs()) == (True, False, True, False)


def test_a_boundary_states_a_model_change_and_only_a_change() -> None:
    state = _two_runs()
    first_run, second_run = (run.invocation.run_id for run in state.runs)
    same = _with_model(_with_model(state, first_run, "model-a"), second_run, "model-a")
    changed = _with_model(
        _with_model(state, first_run, "model-a"), second_run, "model-b"
    )
    boundary_step = state.steps[2]

    unchanged = invocation_boundary(same, boundary_step, same.run(second_run))
    moved = invocation_boundary(changed, boundary_step, changed.run(second_run))

    assert unchanged is not None
    assert (unchanged.previous_model, unchanged.model) == (None, None)
    assert moved is not None
    assert (moved.previous_model, moved.model) == ("model-a", "model-b")


def test_a_run_without_an_origin_is_triggered_by_its_caller() -> None:
    state = _two_runs()
    run = state.runs[0]
    boundary = invocation_boundary(
        state,
        state.steps[0],
        run.model_copy(
            update={
                "invocation": run.invocation.model_copy(
                    update={
                        "communication_origin": None,
                        "wake_message_id": None,
                    }
                )
            }
        ),
    )

    assert boundary is not None
    assert boundary.trigger.kind is InvocationTriggerKind.CALLER
