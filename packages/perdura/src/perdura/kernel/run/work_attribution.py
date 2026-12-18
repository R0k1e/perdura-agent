"""Determine Step scope from exact Work evidence in the owning Context."""

from __future__ import annotations

from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import WorkItemId


def step_work_scope(
    context: ContextState, step: StepProjection
) -> tuple[WorkItemId, ...]:
    if step.mode is not StepMode.NORMAL:
        return ()
    latest = context.latest_step(step.run_id)
    for identity in step.wake_message_ids:
        frame = context.inbox.frame(identity)
        if not (
            latest is not None
            and frame.meta.name == STEP_REPORT
            and frame.meta.caused_by == latest.terminal_message_id
        ):
            return ()

    # A Step with no independent wake continues the preceding Step's scope
    # only while that scope is still active.
    if latest is not None:
        return tuple(
            item_id
            for item_id in latest.work_item_ids
            if context.work.require(item_id).phase is WorkPhase.ACTIVE
        )
    return ()
