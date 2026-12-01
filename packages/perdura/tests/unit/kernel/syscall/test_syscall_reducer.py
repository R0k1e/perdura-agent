from __future__ import annotations

import pytest
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.syscall.messages import (
    SYSCALL_AUTHORIZATION_NOTED,
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_FAILED,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    SyscallAuthorizationNoted,
    SyscallExecutionStarted,
    SyscallRequested,
    SyscallSettledInError,
    SyscallSucceeded,
    reduce_syscall_message,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)


def _message(
    message_id: str,
    name: str,
    data: SyscallRequested
    | SyscallExecutionStarted
    | SyscallSucceeded
    | SyscallSettledInError,
    *,
    caused_by: str | None = None,
    at: float = 1.0,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:syscall"),
            ),
            at=OccurredAt(at),
            caused_by=MessageId(caused_by) if caused_by is not None else None,
        ),
        data=data,
    )


def _request_message() -> Message:
    return _message(
        "request-message",
        SYSCALL_REQUESTED,
        SyscallRequested(
            host_handle_source_operation_id=None,
            operation_id=OperationId("operation-1"),
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            origin=StepOperationOrigin(step_id=StepId("step-1")),
            request=SyscallRequest(
                name=SyscallName("shell.execute"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"command": "pwd"},
            ),
            deadline_at=OccurredAt(30.0),
        ),
    )


def _executing(
    state: OperationState,
    operation_id: OperationId | None = None,
) -> OperationState:
    return reduce_syscall_message(
        state,
        _message(
            "execution-message",
            SYSCALL_EXECUTION_STARTED,
            SyscallExecutionStarted(
                operation_id=operation_id or OperationId("operation-1")
            ),
            caused_by="request-message",
            at=1.5,
        ),
    )


def test_reducer_records_one_request_and_one_success() -> None:
    requested = reduce_syscall_message(OperationState(), _request_message())
    succeeded = reduce_syscall_message(
        _executing(requested),
        _message(
            "success-message",
            SYSCALL_SUCCEEDED,
            SyscallSucceeded(
                operation_id=OperationId("operation-1"),
                result=SyscallResult(value={"exit_code": 0}),
            ),
            caused_by="request-message",
        ),
    )

    record = succeeded.require(OperationId("operation-1"))
    assert record.outcome is OperationOutcome.SUCCEEDED
    assert record.request_message_id == MessageId("request-message")
    assert record.terminal_message_id == MessageId("success-message")


def test_reducer_rejects_duplicate_request_and_multiple_terminal_results() -> None:
    requested = reduce_syscall_message(OperationState(), _request_message())
    with pytest.raises(ValueError, match="duplicate request"):
        reduce_syscall_message(requested, _request_message())

    succeeded = reduce_syscall_message(
        _executing(requested),
        _message(
            "success-message",
            SYSCALL_SUCCEEDED,
            SyscallSucceeded(
                operation_id=OperationId("operation-1"),
                result=SyscallResult(value=None),
            ),
            caused_by="request-message",
        ),
    )
    with pytest.raises(ValueError, match="conflicting settlement"):
        reduce_syscall_message(
            succeeded,
            _message(
                "failure-message",
                SYSCALL_FAILED,
                SyscallSettledInError(
                    operation_id=OperationId("operation-1"),
                    error=SyscallError(
                        category=SyscallErrorCategory.EXTERNAL,
                        code=SyscallErrorCode("failed"),
                        developer=DeveloperDiagnostic(summary="Failed"),
                        agent_sentence="Failed",
                        details=None,
                    ),
                ),
                caused_by="request-message",
            ),
        )


@pytest.mark.parametrize("caused_by", [None, "another-message"])
def test_terminal_requires_exact_request_causal_parent(
    caused_by: str | None,
) -> None:
    requested = reduce_syscall_message(OperationState(), _request_message())

    with pytest.raises(ValueError, match="caused_by"):
        reduce_syscall_message(
            _executing(requested),
            _message(
                "success-message",
                SYSCALL_SUCCEEDED,
                SyscallSucceeded(
                    operation_id=OperationId("operation-1"),
                    result=SyscallResult(value=True),
                ),
                caused_by=caused_by,
            ),
        )


def test_terminal_requires_a_prior_same_log_request() -> None:
    with pytest.raises(ValueError, match="no prior request"):
        reduce_syscall_message(
            OperationState(),
            _message(
                "success-message",
                SYSCALL_SUCCEEDED,
                SyscallSucceeded(
                    operation_id=OperationId("missing"),
                    result=SyscallResult(value=True),
                ),
                caused_by="request-message",
            ),
        )


def test_operation_carries_the_real_clock_of_both_messages() -> None:
    # A Step inference carries the decision id derived from its Step, which is
    # the only id the request reducer admits for `model.infer`.
    decision_id = OperationId(
        derive_operation_id(
            step_id="step-1",
            operation_ordinal=DECISION_OPERATION_ORDINAL,
        )
    )
    requested = reduce_syscall_message(
        OperationState(),
        _message(
            "request-message",
            SYSCALL_REQUESTED,
            SyscallRequested(
                host_handle_source_operation_id=None,
                operation_id=decision_id,
                context_id=ContextId("context-1"),
                run_id=RunId("run-1"),
                origin=StepOperationOrigin(step_id=StepId("step-1")),
                request=SyscallRequest(
                    name=SyscallName("model.infer"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={},
                ),
                deadline_at=OccurredAt(30.0),
            ),
            at=10.0,
        ),
    )
    pending = requested.require(decision_id)
    assert pending.requested_at == 10.0
    assert pending.terminal_at is None

    succeeded = reduce_syscall_message(
        _executing(requested, decision_id),
        _message(
            "success-message",
            SYSCALL_SUCCEEDED,
            SyscallSucceeded(
                operation_id=decision_id,
                result=SyscallResult(value=None),
            ),
            caused_by="request-message",
            at=12.5,
        ),
    )
    record = succeeded.require(decision_id)
    assert record.requested_at == 10.0
    assert record.terminal_at == 12.5


def test_failed_operation_also_carries_its_terminal_clock() -> None:
    requested = reduce_syscall_message(
        OperationState(),
        _message(
            "request-message",
            SYSCALL_REQUESTED,
            SyscallRequested(
                host_handle_source_operation_id=None,
                operation_id=OperationId("operation-1"),
                context_id=ContextId("context-1"),
                run_id=RunId("run-1"),
                origin=StepOperationOrigin(step_id=StepId("step-1")),
                request=SyscallRequest(
                    name=SyscallName("shell.execute"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={},
                ),
                deadline_at=OccurredAt(30.0),
            ),
            at=3.0,
        ),
    )
    failed = reduce_syscall_message(
        _executing(requested),
        _message(
            "failure-message",
            SYSCALL_FAILED,
            SyscallSettledInError(
                operation_id=OperationId("operation-1"),
                error=SyscallError(
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("provider_failed"),
                    developer=DeveloperDiagnostic(summary="provider failed"),
                    agent_sentence="provider failed",
                    details={},
                ),
            ),
            caused_by="request-message",
            at=4.25,
        ),
    )
    record = failed.require(OperationId("operation-1"))
    assert record.requested_at == 3.0
    assert record.terminal_at == 4.25


def _authorization(message_id: str, state: OperationAuthorizationState) -> Message:
    return _message(
        f"authorization-{message_id}-{state.value}",
        SYSCALL_AUTHORIZATION_NOTED,
        SyscallAuthorizationNoted(
            operation_id=OperationId("operation-1"),
            authorization=OperationAuthorization(
                state=state,
                request_message_ids=(MessageId(message_id),),
                goal_epoch=0,
            ),
        ),
        caused_by="request-message",
    )


def test_a_later_card_replaces_a_grant_before_the_effect_starts() -> None:
    requested = reduce_syscall_message(OperationState(), _request_message())
    waiting = reduce_syscall_message(
        requested, _authorization("card-1", OperationAuthorizationState.AWAITING)
    )
    granted = reduce_syscall_message(
        waiting, _authorization("card-1", OperationAuthorizationState.GRANTED)
    )
    replaced = reduce_syscall_message(
        granted, _authorization("card-2", OperationAuthorizationState.AWAITING)
    )
    record = replaced.require(OperationId("operation-1"))
    assert record.phase is OperationPhase.REQUEST_COMMITTED
    assert record.authorization is not None
    assert record.authorization.state is OperationAuthorizationState.AWAITING
    assert record.authorization.request_message_ids == (MessageId("card-2"),)

    with pytest.raises(ValueError, match="authorization note conflicts"):
        reduce_syscall_message(
            granted, _authorization("card-1", OperationAuthorizationState.AWAITING)
        )
    with pytest.raises(ValueError, match="pre-effect"):
        reduce_syscall_message(
            _executing(requested),
            _authorization("card-1", OperationAuthorizationState.AWAITING),
        )


def test_a_second_execution_start_is_an_illegal_transition() -> None:
    requested = reduce_syscall_message(OperationState(), _request_message())
    started = _executing(requested)
    with pytest.raises(ValueError, match="illegal transition"):
        _executing(started)
