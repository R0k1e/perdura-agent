"""What each stage of a call makes of its row, and the fact that says so.

The row holds the call: what was asked, how it ended and when. A fact names
the call and repeats none of that. Only what the row does not keep, because a
later stage replaces it, stands in the fact of the stage.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    OperationPhase,
    StepOperationOrigin,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.delivery.models import OutboundDelivery
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.operation.lifecycle import transition_operation
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.operation.result_storage import result_value_ref
from perdura.kernel.syscall.commands import (
    OperationEnd,
    OperationPostponed,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.kernel.syscall.messages import (
    END_MESSAGE_NAMES,
    SYSCALL_AUTHORIZATION_NOTED,
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_POSTPONED,
    SYSCALL_QUEUED,
    SYSCALL_REQUESTED,
    SyscallAuthorizationNoted,
    SyscallEnded,
    SyscallExecutionStarted,
    SyscallPostponed,
    SyscallQueued,
    SyscallRequested,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from pydantic import BaseModel


def operation_stages(
    command: RecordOperation, held: NativeOperationRecord | None
) -> Iterator[tuple[Message, NativeOperationRecord]]:
    """The fact of every stage this commit writes, and the Operation after it.

    Whether the caller may request it is not asked here: that needs its Context.
    """

    identity, at = command.operation_id, command.occurred_at
    if command.request is not None:
        if held is not None:
            raise ValueError(
                f"A call has a duplicate request; operation_id={identity!r}"
            )
        held = _requested(command.request)
        yield (
            _message(
                SYSCALL_REQUESTED,
                held.request_message_id,
                SyscallRequested.of(held),
                at=held.requested_at,
                caused_by=None,
            ),
            held,
        )
    if held is None:
        raise ValueError(f"Operation not found: {identity} has no prior request")
    asked = held.request_message_id
    if (authorization := command.authorization) is not None:
        noted = authorization.authorization
        held = _authorized(held, noted)
        yield (
            _message(
                SYSCALL_AUTHORIZATION_NOTED,
                authorization.message_id,
                SyscallAuthorizationNoted(operation_id=identity, authorization=noted),
                at=at,
                caused_by=asked,
            ),
            held,
        )
    if (queued := command.queued) is not None:
        if held.phase is not OperationPhase.REQUEST_COMMITTED:
            raise ValueError("Only a call that has not started can be queued")
        held = _limited(held, queued.limit_seconds, at)
        yield (
            _message(
                SYSCALL_QUEUED,
                queued.message_id,
                SyscallQueued(operation_id=identity, deadline_at=held.deadline_at),
                at=at,
                caused_by=asked,
            ),
            held,
        )
    if (started := command.started) is not None:
        held = _started(held, started)
        yield (
            _message(
                SYSCALL_EXECUTION_STARTED,
                started.message_id,
                SyscallExecutionStarted(
                    operation_id=identity,
                    returned_handle=started.returned_handle,
                    deadline_at=held.deadline_at if started.returned_handle else None,
                ),
                at=at,
                caused_by=asked,
            ),
            held,
        )
    end, message_id = command.end, command.end_message_id
    if end is None or message_id is None:
        return
    if isinstance(end, OperationPostponed):
        held = _postponed(held, end)
        name, data = (
            SYSCALL_POSTPONED,
            SyscallPostponed(
                operation_id=identity,
                error=end.error,
                next_attempt_at=end.next_attempt_at,
            ),
        )
    else:
        held = _ended(held, end, message_id, at)
        name, data = END_MESSAGE_NAMES[end.outcome], SyscallEnded(operation_id=identity)
    yield _message(name, message_id, data, at=at, caused_by=asked), held


def _requested(request: RecordSyscallRequest) -> NativeOperationRecord:
    _require_derived_decision_id(request)
    return NativeOperationRecord(
        operation_id=request.operation_id,
        context_id=request.context_id,
        run_id=request.run_id,
        origin=request.origin,
        request=request.request,
        request_message_id=request.message_id,
        requested_at=request.occurred_at,
        deadline_at=request.deadline_at,
        # A request states its deadline from its own time.
        limit_seconds=None
        if request.deadline_at is None
        else request.deadline_at - request.occurred_at,
        host_admission=request.host_admission,
        host_source_operation_id=request.host_source_operation_id,
        host_handle_source_operation_id=request.host_handle_source_operation_id,
        phase=OperationPhase.REQUEST_COMMITTED,
    )


def _authorized(
    held: NativeOperationRecord, noted: OperationAuthorization
) -> NativeOperationRecord:
    if held.phase is not OperationPhase.REQUEST_COMMITTED:
        raise ValueError(
            "An authorization is noted before the effect; "
            f"operation_id={held.operation_id!r} phase={held.phase.value!r}"
        )
    if held.authorization == noted:
        return held
    if not _authorization_follows(held.authorization, noted):
        raise ValueError(
            "The authorization note conflicts with the one before it; "
            f"operation_id={held.operation_id!r}"
        )
    return held.model_copy(update={"authorization": noted})


def _started(
    held: NativeOperationRecord, started: RecordSyscallExecutionStarted
) -> NativeOperationRecord:
    executing = _with_delivery(
        transition_operation(held, OperationPhase.EXECUTING),
        lambda delivery: {"attempts": delivery.attempts + 1, "next_attempt_at": None},
    ).model_copy(update={"started_at": started.occurred_at})
    if not started.returned_handle:
        return executing
    return _limited(executing, started.limit_seconds, started.occurred_at)


def _limited(
    held: NativeOperationRecord, seconds: float | None, at: OccurredAt
) -> NativeOperationRecord:
    """The call of a Handle, whose work may take that long from `at` on."""

    return held.model_copy(
        update={
            "returned_handle": True,
            "limit_seconds": seconds,
            "deadline_at": None if seconds is None else OccurredAt(at + seconds),
        }
    )


def _postponed(
    held: NativeOperationRecord, end: OperationPostponed
) -> NativeOperationRecord:
    # A postponed attempt certainly had no effect, so the call has not started.
    return _with_delivery(
        transition_operation(held, OperationPhase.REQUEST_COMMITTED),
        lambda _: {"next_attempt_at": end.next_attempt_at, "last_error": end.error},
    ).model_copy(update={"started_at": None})


def _ended(
    held: NativeOperationRecord,
    end: OperationEnd,
    message_id: MessageId,
    at: OccurredAt,
) -> NativeOperationRecord:
    if end.shell_execution is not None and (
        held.request.name != "shell.invocation"
        or held.phase is not OperationPhase.EXECUTING
    ):
        raise ValueError("Shell execution timing requires a started invocation")
    settled = transition_operation(
        held,
        OperationPhase.SETTLED,
        message_id=message_id,
        occurred_at=at,
        outcome=end.outcome,
        result=end.result,
        error=end.error,
    )
    kept = {
        name: value
        for name, value in (
            ("shell_execution", end.shell_execution),
            (
                "value_ref",
                None
                if end.result is None
                else result_value_ref(held.request.name, end.result.value),
            ),
            ("sources", None if end.result is None else end.sources),
        )
        if value
    }
    return settled.model_copy(update=kept) if kept else settled


def _with_delivery(
    operation: NativeOperationRecord,
    changes: Callable[[OutboundDelivery], dict[str, object]],
) -> NativeOperationRecord:
    if operation.delivery is None:
        return operation
    delivery = operation.delivery
    return operation.model_copy(
        update={"delivery": delivery.model_copy(update=changes(delivery))}
    )


def _require_derived_decision_id(request: RecordSyscallRequest) -> None:
    """Refuse a Step inference that is not the Step's own decision operation.

    A Step holds at most one decision, and every reader finds it by the id
    derived from the Step and the decision ordinal. Deciding that here, where
    the operation is requested, is what makes the derived id the whole answer:
    a second inference for the same Step can never be committed, so no reader
    has to re-check the rule over the Step's operations.
    """

    origin = request.origin
    if request.request.name != MODEL_INFER_SYSCALL or not isinstance(
        origin, StepOperationOrigin
    ):
        return
    expected = OperationId(
        derive_operation_id(
            step_id=str(origin.step_id), operation_ordinal=DECISION_OPERATION_ORDINAL
        )
    )
    if request.operation_id != expected:
        raise ValueError(
            "A Step inference must carry the decision OperationId derived from its "
            f"Step; step_id={origin.step_id!r} "
            f"operation_id={request.operation_id!r} expected={expected!r}"
        )


def _authorization_follows(
    current: OperationAuthorization | None, noted: OperationAuthorization
) -> bool:
    """The same card may be granted. A later card may wait again before the effect.

    The phase is already ``REQUEST_COMMITTED``. A grant is not reopened onto
    the same card, and a different goal cannot replace the recorded wait.
    """

    if current is None:
        return True
    if current.goal_epoch != noted.goal_epoch:
        return False
    same_cards = current.request_message_ids == noted.request_message_ids
    if (
        current.state is OperationAuthorizationState.AWAITING
        and noted.state is OperationAuthorizationState.GRANTED
    ):
        return same_cards
    return (
        noted.state is OperationAuthorizationState.AWAITING
        and not same_cards
        and current.state
        in {OperationAuthorizationState.AWAITING, OperationAuthorizationState.GRANTED}
    )


def _message(
    name: MessageName,
    message_id: MessageId,
    data: BaseModel,
    *,
    at: OccurredAt,
    caused_by: MessageId | None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                component_id=RuntimeComponentId("actor:syscall"),
                content_authority=MessageAuthority.RUNTIME,
            ),
            at=at,
            caused_by=caused_by,
        ),
        data=data,
    )


__all__ = ["operation_stages"]
