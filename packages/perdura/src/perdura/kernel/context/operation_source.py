"""Who an unsettled Operation acts for, and whether that source is still live.

Every authorization check of a call asks this one rule. An origin proves its
identity with its own evidence, a Step with its Run and a CodeRun with its
claim; the conditions on the Context, the Operation and the goal are shared.
An origin that has no such evidence is refused.
"""

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.syscall import (
    CodeOperationOrigin,
    CodeRunOperationOrigin,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
)
from perdura.abi.plugin.channel import OperationCommunicationOrigin
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId, MessageId, OperationId
from pydantic import BaseModel, ConfigDict, Field


class CodeRunCaller(BaseModel):
    """A call a CodeRun makes. It names no Run, so no Run operation accepts it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    operation_id: OperationId


class CodeRunOperationSource(BaseModel):
    """One Operation of a CodeRun and the goal it was admitted under."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    claim_message_id: MessageId
    operation_id: OperationId
    goal_epoch: int = Field(ge=0)


LiveOperationSource = OperationCommunicationOrigin | CodeRunOperationSource


def operation_source(
    state: ContextState, operation: OperationRecord, *, goal_epoch: int
) -> LiveOperationSource:
    """The source a recorded Operation's own origin names."""

    origin = operation.origin
    if isinstance(origin, CodeRunOperationOrigin):
        return CodeRunOperationSource(
            context_id=operation.context_id,
            claim_message_id=origin.claim_message_id,
            operation_id=operation.operation_id,
            goal_epoch=goal_epoch,
        )
    if isinstance(origin, StepOperationOrigin | CodeOperationOrigin):
        step_id = state.operations.origin_step_id(operation)
        if operation.run_id is not None and step_id is not None:
            return OperationCommunicationOrigin(
                context_id=operation.context_id,
                run_id=operation.run_id,
                step_id=step_id,
                operation_id=operation.operation_id,
                goal_epoch=goal_epoch,
            )
    raise ContextCommandRefused("This operation has no execution that can be asked")


class CodeRunCancelled(ContextCommandRefused):
    """A person or a new goal cancelled the code whose call asks."""


def validate_live_operation_permission_origin(
    source: LiveOperationSource,
    current: ContextState,
    *,
    require_interactive: bool = True,
) -> None:
    """A held operation can ask in its original goal without reviving its source."""

    operation = current.operations.get(source.operation_id)
    if (
        current.record.lifecycle is not ContextLifecycle.OPEN
        or current.record.opened_message_id is None
        or source.context_id != current.record.context_id
        or operation is None
        or operation.context_id != source.context_id
        or operation.phase
        not in {OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING}
    ):
        raise ContextCommandRefused(
            "Permission request has no exact live originating operation"
        )
    if (
        current.record.permission_goal_epoch != source.goal_epoch
        or current.record.paused
    ):
        raise ContextCommandRefused(
            "Permission request operation is stopped or belongs to an unavailable goal"
        )
    if isinstance(source, CodeRunOperationSource):
        _require_live_code(
            source, operation, current, require_interactive=require_interactive
        )
        return
    _require_live_step(
        source, operation, current, require_interactive=require_interactive
    )


def _require_live_code(
    source: CodeRunOperationSource,
    operation: OperationRecord,
    current: ContextState,
    *,
    require_interactive: bool,
) -> None:
    origin = operation.origin
    if (
        operation.run_id is not None
        or not isinstance(origin, CodeRunOperationOrigin)
        or origin.claim_message_id != source.claim_message_id
    ):
        raise ContextCommandRefused(
            "Permission request has no exact live originating operation"
        )
    queue = current.code_runs
    claim = queue.running_claim(source.claim_message_id)
    submission = queue.running_submission(source.claim_message_id)
    if claim is None or submission is None:
        # The work of a Handle goes on after the code that started it ended.
        if (
            isinstance(operation, NativeOperationRecord)
            and operation.host_handle_source_operation_id is not None
            and operation.phase is OperationPhase.EXECUTING
        ):
            return
        raise ContextCommandRefused("The code that made this call has ended")
    if submission.cancel_reason is not None:
        raise CodeRunCancelled("The code that made this call was cancelled")
    request = submission.inference_origin
    if (
        claim.context_id != source.context_id
        or claim.goal_revision != queue.goal_revision.value
        or (
            require_interactive
            and request is not None
            and current.run(request.run_id).configuration.settings.interaction_mode
            is RunInteractionMode.NON_INTERACTIVE
        )
    ):
        raise ContextCommandRefused(
            "Permission request operation is stopped or belongs to an unavailable goal"
        )


def _require_live_step(
    source: OperationCommunicationOrigin,
    operation: OperationRecord,
    current: ContextState,
    *,
    require_interactive: bool,
) -> None:
    if (
        operation.run_id != source.run_id
        or current.operations.origin_step_id(operation) != source.step_id
    ):
        raise ContextCommandRefused(
            "Permission request has no exact live originating operation"
        )
    run = current.run(source.run_id)
    step = current.step(source.step_id)
    if (
        (step.context_id, step.run_id) != (source.context_id, source.run_id)
        or run.permission_goal_epoch != source.goal_epoch
        or run.pause_requested
        or run.cancellation_mode is not None
        or run.cancellation_reason is not None
        or run.error is not None
        or (
            current.record.control_action is ContextControlAction.CANCEL
            and current.record.control_execution_id in {None, source.run_id}
        )
        or (
            require_interactive
            and run.configuration.settings.interaction_mode
            is RunInteractionMode.NON_INTERACTIVE
        )
    ):
        raise ContextCommandRefused(
            "Permission request operation is stopped or belongs to an unavailable goal"
        )
