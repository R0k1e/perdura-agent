"""A later exact requirement replaces a recorded grant. The same card does not."""

from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.infra.runtime.execution.pre_effect_authorization import (
    authorization_note_target,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)


def _operation(
    authorization: OperationAuthorization | None = None,
) -> OperationRecord:
    return OperationRecord(
        operation_id=OperationId("operation-1"),
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        origin=StepOperationOrigin(step_id=StepId("step-1")),
        request=SyscallRequest(
            name=SyscallName("shell.execute"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("request"),
        deadline_at=None,
        requested_at=OccurredAt(1),
        phase=OperationPhase.REQUEST_COMMITTED,
        authorization=authorization,
    )


def _note(
    message_id: str, state: OperationAuthorizationState
) -> OperationAuthorization:
    return OperationAuthorization(
        state=state,
        request_message_ids=(MessageId(message_id),),
        goal_epoch=4,
    )


def test_the_same_waiting_card_is_not_recorded_again() -> None:
    operation = _operation(_note("card-1", OperationAuthorizationState.AWAITING))
    assert (
        authorization_note_target(
            operation,
            state=OperationAuthorizationState.AWAITING,
            request_message_ids=(MessageId("card-1"),),
            goal_epoch=4,
        )
        is None
    )


def test_a_later_card_replaces_a_grant_and_a_different_wait() -> None:
    granted = _operation(_note("card-1", OperationAuthorizationState.GRANTED))
    assert authorization_note_target(
        granted,
        state=OperationAuthorizationState.AWAITING,
        request_message_ids=(MessageId("card-2"),),
        goal_epoch=9,
    ) == ((MessageId("card-2"),), 9)
    waiting = _operation(_note("card-1", OperationAuthorizationState.AWAITING))
    assert authorization_note_target(
        waiting,
        state=OperationAuthorizationState.AWAITING,
        request_message_ids=(MessageId("card-2"),),
        goal_epoch=9,
    ) == ((MessageId("card-2"),), 9)


def test_a_grant_note_keeps_the_card_already_recorded() -> None:
    granted = _operation(_note("card-1", OperationAuthorizationState.GRANTED))
    assert authorization_note_target(
        granted,
        state=OperationAuthorizationState.GRANTED,
        request_message_ids=(MessageId("card-2"),),
        goal_epoch=9,
    ) == ((MessageId("card-1"),), 4)
    fresh = _operation()
    assert authorization_note_target(
        fresh,
        state=OperationAuthorizationState.GRANTED,
        request_message_ids=(MessageId("card-1"),),
        goal_epoch=4,
    ) == ((MessageId("card-1"),), 4)
