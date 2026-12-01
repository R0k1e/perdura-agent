"""Native Run boundary admission refuses a return or a park that open Work holds."""

from helpers.declared_waker_fixtures import (
    exit_command,
    state_with_prior_run,
    work_item,
)
from helpers.python_values import python_value_ref
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkItemRecord, WorkPhase, WorkState
from perdura.kernel.execution.models import ErrorCategory, StepTerminalKind
from perdura.kernel.run.boundary_admission import admit_run_boundary
from perdura.kernel.run.boundary_refusal import RunBoundaryKind, RunBoundaryNextAction
from perdura.kernel.run.commands import RunContinue, RunReturn
from perdura.primitive.identities import WorkItemId


def _state_with_work(*items: WorkItemRecord) -> ContextState:
    state = state_with_prior_run()
    return state.model_copy(update={"work": WorkState(items=items)})


def test_run_return_is_refused_while_context_work_remains_open() -> None:
    item = work_item(phase=WorkPhase.READY, name="open-work")
    state = _state_with_work(item)
    command = exit_command(transition=RunReturn(value=python_value_ref("run-result")))

    refused = admit_run_boundary(command, state, will_be_woken=True)

    assert refused.terminal.kind is StepTerminalKind.FAILED
    assert isinstance(refused.transition, RunContinue)
    assert refused.terminal.error is not None
    assert refused.terminal.error.category is ErrorCategory.POLICY_DENIED
    refusal = refused.terminal.error.boundary_refusal
    assert refusal is not None
    assert refusal.boundary is RunBoundaryKind.SUCCEED
    assert [(held.work_item_id, held.next_action) for held in refusal.held_by] == [
        (WorkItemId("open-work"), RunBoundaryNextAction.OPEN_AT_RETURN)
    ]


def test_run_return_passes_boundary_once_context_work_is_closed() -> None:
    state = _state_with_work(
        work_item(phase=WorkPhase.COMPLETED, name="done-work"),
        work_item(phase=WorkPhase.CANCELLED, name="dropped-work"),
    )
    command = exit_command(transition=RunReturn(value=python_value_ref("run-result")))

    assert admit_run_boundary(command, state, will_be_woken=False) is command


def test_wait_with_active_context_work_requires_a_wake() -> None:
    item = work_item(name="active-work")
    state = _state_with_work(item)

    refused = admit_run_boundary(exit_command(), state, will_be_woken=False)

    assert refused.terminal.kind is StepTerminalKind.FAILED
    assert isinstance(refused.transition, RunContinue)
    assert refused.terminal.error is not None
    refusal = refused.terminal.error.boundary_refusal
    assert refusal is not None
    assert refusal.boundary is RunBoundaryKind.WAIT
    assert tuple(held.work_item_id for held in refusal.held_by) == (item.work_item_id,)


def test_wait_passes_boundary_when_a_wake_is_already_admitted() -> None:
    state = _state_with_work(work_item(name="active-work"))
    command = exit_command()

    assert admit_run_boundary(command, state, will_be_woken=True) is command
