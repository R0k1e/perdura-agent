"""Who an unsettled Operation acts for, and whether that source is still live.

Every authorization check of a call asks this one rule. An origin proves its
identity with its own evidence, a Step with its Run and a CodeRun with its
claim; the conditions on the Context, the Operation and the goal are shared.
An origin that has no such evidence is refused.
"""

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.syscall import (
    CodeOperationOrigin,
    CodeRunOperationOrigin,
    OperationOutcomeCertainty,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
)
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.abi.plugin.channel import OperationCommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.code_run_state import CodeRunClaim, CodeRunOutcome
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.unread_configuration import run_interaction_mode
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id, run_position
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId, EndpointId, MessageId, OperationId
from pydantic import BaseModel, ConfigDict, Field


def caller_endpoint(state: ContextState, caller: ContextCaller) -> EndpointId:
    """The endpoint a call acts as: its Run's, or the Agent's own for code."""

    if caller.run_id is None:
        return context_endpoint_id(caller.context_id)
    return run_by_id(state, caller.run_id).responsible_endpoint_id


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


def calling_code(
    state: ContextState, operation: OperationRecord
) -> CodeRunClaim | None:
    """The claim a call of code still acts for: its running one, or its ended one.

    The end of the code ends only its waiting. A call that waits for an
    approval, or runs on one, is durable: it stays the call of the claim that
    made it, until its Context is closed, paused or cancelled, or works under
    other instructions. Code the Host lost while an effect of it may have run
    leaves none of its calls open.
    """

    origin = operation.origin
    record = state.record
    if not isinstance(origin, CodeRunOperationOrigin) or operation.run_id is not None:
        return None
    queue = state.code_runs
    claim = queue.running_claim(origin.claim_message_id)
    ended = (
        None
        if claim is not None
        else next(
            (
                settlement
                for settlement in reversed(queue.settled)
                if settlement.claim.claim_id == origin.claim_message_id
            ),
            None,
        )
    )
    if ended is not None:
        authorization = operation.authorization
        if (
            authorization is None
            or authorization.goal_epoch != record.permission_goal_epoch
            or (
                ended.outcome is CodeRunOutcome.INTERRUPTED
                and any(
                    call.certainty is OperationOutcomeCertainty.MAY_HAVE_RUN
                    and call.name not in WAIT_ONLY_SYSCALLS
                    for call in ended.operations
                )
            )
        ):
            return None
        claim = ended.claim
    if (
        claim is None
        or operation.phase
        not in {OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING}
        or record.lifecycle is not ContextLifecycle.OPEN
        or record.opened_message_id is None
        or record.paused
        or claim.context_id != record.context_id
        or claim.goal_revision != queue.goal_revision.value
        or _stopped_since_request(state, operation)
    ):
        return None
    return claim


def _stopped_since_request(state: ContextState, operation: OperationRecord) -> bool:
    """Whether a person cancelled the Context's work after this call began."""

    record = state.record
    return (
        record.control_action is ContextControlAction.CANCEL
        and record.control_occurred_at is not None
        and record.control_occurred_at >= operation.requested_at
    )


def only_waits(operation: OperationRecord) -> bool:
    """Whether the call only waits, so an input it did not return is given back.

    The answer to the approval of any other call was for that call alone.
    """

    return (
        operation.request.name in WAIT_ONLY_SYSCALLS and operation.authorization is None
    )


def tells_its_own_end(state: ContextState, operation: OperationRecord) -> bool:
    """Whether the end of a call reaches the model as an input of its own.

    Nobody awaits a call that outlived its code. One that ends because a
    person stopped the Context's work tells nobody: it must not start new work.
    """

    return (
        state.record.lifecycle is ContextLifecycle.OPEN
        and outlived_its_code(state, operation)
        # Code that got a Handle reads the end there.
        and not (
            isinstance(operation, NativeOperationRecord) and operation.returned_handle
        )
        and not _stopped_since_request(state, operation)
    )


def outlived_its_code(state: ContextState, operation: OperationRecord) -> bool:
    """Whether a call waited for an approval and its code has ended by now."""

    origin = operation.origin
    return (
        isinstance(origin, CodeRunOperationOrigin)
        and operation.run_id is None
        and operation.authorization is not None
        and state.code_runs.running_claim(origin.claim_message_id) is None
    )


def calls_left_by_code(state: ContextState) -> tuple[OperationRecord, ...]:
    """The calls that still wait for an approval after their code ended."""

    return tuple(
        operation
        for operation in state.current_operations.operations
        if operation.phase is OperationPhase.REQUEST_COMMITTED
        and outlived_its_code(state, operation)
    )


class CodeRunCancelled(ContextCommandRefused):
    """A person or a new goal cancelled the code whose call asks."""


class DetachedCallCannotAsk(ContextCommandRefused):
    """A person decided on this call after its code ended; it asks no more."""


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
        if isinstance(operation, NativeOperationRecord) and (
            operation.returned_handle
            or (
                operation.outlives_its_code
                and operation.phase is OperationPhase.EXECUTING
            )
        ):
            return
        if calling_code(current, operation) is None:
            raise ContextCommandRefused("The code that made this call has ended")
        # A call that outlives its code goes on, but nobody waits for it to ask.
        if require_interactive:
            raise DetachedCallCannotAsk("The code that made this call has ended")
        return
    if submission.cancel_reason is not None:
        raise CodeRunCancelled("The code that made this call was cancelled")
    request = submission.inference_origin
    if require_interactive and request is not None:
        admission = queue.inference_admission(request.operation_id)
        interaction_mode = (
            run_interaction_mode(run_by_id(current, request.run_id))
            if admission is None
            and request.run_id is not None
            and run_position(current, request.run_id) is not None
            else None
            if admission is None
            else admission.interaction_mode
        )
        if (
            interaction_mode is None
            or interaction_mode is RunInteractionMode.NON_INTERACTIVE
        ):
            raise ContextCommandRefused(
                "Permission request operation is stopped or belongs to an unavailable goal"
            )
    if (
        claim.context_id != source.context_id
        or claim.goal_revision != queue.goal_revision.value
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
    run = run_by_id(current, source.run_id)
    step = legacy_steps.step_by_id(current, source.step_id)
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
