"""Determine Step scope from exact Work evidence in the owning Context."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    WorkChangeLine,
    line_wakes_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import (
    WORK_WAIT_DEADLINE_NOTICED,
    WORK_WAIT_RESOLVED,
)
from perdura.kernel.context.work.models import WorkWaitDeadlineNoticed, WorkWaitResolved
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.admission_wait_facts import admission_wait_id
from perdura.kernel.run.inbox_models import RunInboxFrame
from perdura.kernel.run.messages import WaitResolutionAtAdmission
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import MessageId, WorkItemId


@dataclass(frozen=True)
class _WaitOutcomeLine:
    work_item_id: WorkItemId
    resolution_ids: tuple[MessageId, ...]


def step_work_scope(
    context: ContextState,
    step: StepProjection,
    definitions: EffectiveMessageDefinitionRegistry,
    resolutions: tuple[WaitResolutionAtAdmission, ...] = (),
) -> tuple[WorkItemId, ...]:
    if step.mode is not StepMode.NORMAL:
        return ()
    resolved = {resolution.data.work_item_id for resolution in resolutions}
    matched_inputs = {
        identity
        for resolution in resolutions
        for identity in (resolution.caused_by, *resolution.data.resolution_ids)
        if identity is not None
    }
    matched_inputs.update(
        admission_wait_id(step.started_message_id, index)
        for index in range(len(resolutions))
    )
    unclassified = []
    latest = context.latest_step(step.run_id)
    for identity in step.wake_message_ids:
        frame = context.inbox.frame(identity)
        if frame.meta.name in {WORK_WAIT_RESOLVED, WORK_WAIT_DEADLINE_NOTICED}:
            _, message = frame.framed_message(definitions)
            if isinstance(message.data, (WorkWaitResolved, WorkWaitDeadlineNoticed)):
                resolved.add(message.data.work_item_id)
                matched_inputs.add(identity)
                if message.meta.caused_by is not None:
                    matched_inputs.add(message.meta.caused_by)
                if isinstance(message.data, WorkWaitResolved):
                    matched_inputs.update(message.data.resolution_ids)
        elif frame.meta.name == CONTEXT_CHANGED and (
            woken := _wait_outcome_lines(context, frame, definitions)
        ):
            # A wait outcome reaches its Task as the notice that states it.
            for line in woken:
                resolved.add(line.work_item_id)
                matched_inputs.update(line.resolution_ids)
            matched_inputs.add(identity)
            if frame.meta.caused_by is not None:
                matched_inputs.add(frame.meta.caused_by)
        elif not (
            latest is not None
            and frame.meta.name == STEP_REPORT
            and frame.meta.caused_by == latest.terminal_message_id
        ):
            unclassified.append(frame)
    # The message answered by an exact wait match belongs to that same wake.
    matched_inputs.update(
        {
            reply_to
            for frame in unclassified
            if frame.message_id in matched_inputs
            and (reply_to := frame.framed_message(definitions)[1].meta.reply_to)
            is not None
        }
    )
    if any(
        frame.message_id not in matched_inputs
        and not (
            frame.meta.name == CONTEXT_CHANGED
            and frame.meta.caused_by in matched_inputs
        )
        for frame in unclassified
    ):
        return ()
    if resolved:
        return tuple(sorted(resolved))

    # A Step with no independent wake continues the preceding Step's scope
    # only while that scope is still active.
    if latest is not None:
        return tuple(
            item_id
            for item_id in latest.work_item_ids
            if context.work.require(item_id).phase is WorkPhase.ACTIVE
        )
    return ()


def _wait_outcome_lines(
    context: ContextState,
    frame: RunInboxFrame,
    definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[_WaitOutcomeLine, ...]:
    """The wait outcomes of its own items a change notice wakes this Task for.

    Empty unless every waking line of the notice is such an outcome, so a
    notice that also wakes for anything else stays an independent wake.
    """
    _, message = frame.framed_message(definitions)
    if not isinstance(message.data, ContextChanged):
        return ()
    context_id = context.record.context_id
    waking = [
        line for line in message.data.lines if line_wakes_context(line, context_id)
    ]
    outcomes = tuple(
        _WaitOutcomeLine(line.work_item_id, line.resolution_ids)
        for line in waking
        if isinstance(line, WorkChangeLine) and line.work_item_id is not None
    )
    return outcomes if len(outcomes) == len(waking) else ()
