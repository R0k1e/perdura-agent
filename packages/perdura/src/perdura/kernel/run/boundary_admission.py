"""Native Run boundary policy vocabulary shared with Step failure presentation."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.observation_render import build_value_excerpt
from perdura.kernel.execution.return_contract import RETURN_CONTRACT_REJECTION_LOCATION
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.run.boundary_refusal import (
    RunBoundaryHeldBy,
    RunBoundaryKind,
    RunBoundaryNextAction,
    RunBoundaryRefusal,
)
from perdura.kernel.run.boundary_refusal_sentence import boundary_refusal_sentence
from perdura.kernel.run.boundary_refusal_summary import render_refusal_summary
from perdura.kernel.run.commands import RecordStepExit, RunContinue, RunReturn

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState

RUN_RETURN_REJECTION_LOCATION = (
    "kernel.run.boundary_admission.admit_run_boundary.return"
)


def admit_run_boundary(command: RecordStepExit, state: ContextState) -> RecordStepExit:
    """Refuse a return that open Context Work holds.

    A return is refused while any WorkItem of the Context is open, whichever
    Run created it. A refused boundary fails its Step and the Run continues.
    """
    open_items = state.work.open_items(command.context_id)
    error = command.terminal.error
    if (
        open_items
        and error is not None
        and (
            error.return_not_taken
            or error.location == RETURN_CONTRACT_REJECTION_LOCATION
        )
    ):
        goals = "; ".join(f"{item.goal!r} ({item.phase.value})" for item in open_items)
        sentence = f"{error.agent_sentence} Also, Work remains open: {goals}. A return is admitted after these items are completed or cancelled."
        return command.model_copy(
            update={
                "terminal": command.terminal.model_copy(
                    update={
                        "error": error.model_copy(update={"agent_sentence": sentence})
                    }
                )
            }
        )
    if not isinstance(command.transition, RunReturn) or not open_items:
        return command
    return _refuse(
        command,
        state,
        boundary=RunBoundaryKind.SUCCEED,
        held=open_items,
        next_action=RunBoundaryNextAction.OPEN_AT_RETURN,
        compliant_open_items=0,
    )


def _refuse(
    command: RecordStepExit,
    state: ContextState,
    *,
    boundary: RunBoundaryKind,
    held: Iterable[WorkItemRecord],
    next_action: RunBoundaryNextAction,
    compliant_open_items: int,
) -> RecordStepExit:
    if command.terminal.kind is not StepTerminalKind.COMPLETED:
        raise ValueError(f"Run {boundary.value} admission requires a completed Step")
    refusal = RunBoundaryRefusal(
        boundary=boundary,
        held_by=tuple(
            RunBoundaryHeldBy(
                work_item_id=item.work_item_id,
                goal=build_value_excerpt(item.goal, 400),
                phase=item.phase,
                next_action=next_action,
            )
            for item in held
        ),
        compliant_open_items=compliant_open_items,
    )
    return command.model_copy(
        update={
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                output=None,
                error=StepError(
                    category=ErrorCategory.POLICY_DENIED,
                    developer=DeveloperDiagnostic(
                        summary=render_refusal_summary(refusal)
                    ),
                    agent_sentence=boundary_refusal_sentence(refusal),
                    location=RUN_RETURN_REJECTION_LOCATION,
                    boundary_refusal=refusal,
                ),
                failure_origin=StepFailureOrigin.LIVE,
                execution_result=command.terminal.output
                if command.execution is not None
                else None,
            ),
            "transition": RunContinue(),
        }
    )
