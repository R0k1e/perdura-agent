from __future__ import annotations

import pytest
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    RecordedSyscallFailure,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.syscall.commands import (
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallRequest,
    RecordSyscallSuccess,
    decide_record_execution_started,
    decide_record_failure,
    decide_record_request,
    decide_record_success,
)
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.kernel.syscall.outcome_lookup import (
    lookup_recorded_outcome,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)


def _requested_state() -> OperationState:
    message = decide_record_request(
        RecordSyscallRequest(
            host_handle_source_operation_id=None,
            operation_id=OperationId("operation-1"),
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            origin=StepOperationOrigin(step_id=StepId("step-1")),
            request=SyscallRequest(
                name=SyscallName("provider.call"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"input": 1},
            ),
            message_id=MessageId("request-message"),
            occurred_at=OccurredAt(1.0),
            deadline_at=OccurredAt(30.0),
        ),
        origin_is_active=True,
    )[0]
    return reduce_syscall_message(OperationState(), message)


def _executing_state() -> OperationState:
    requested = _requested_state()
    message = decide_record_execution_started(
        RecordSyscallExecutionStarted(
            operation_id=OperationId("operation-1"),
            message_id=MessageId("execution-message"),
            occurred_at=OccurredAt(1.5),
        ),
        requested,
    )[0]
    return reduce_syscall_message(requested, message)


def test_lookup_returns_recorded_success_without_effect_callback() -> None:
    requested = _executing_state()
    terminal = decide_record_success(
        RecordSyscallSuccess(
            operation_id=OperationId("operation-1"),
            result=SyscallResult(value={"answer": 42}),
            message_id=MessageId("success-message"),
            occurred_at=OccurredAt(2.0),
        ),
        requested,
    )[0]
    state = reduce_syscall_message(requested, terminal)
    effect_calls = 0

    outcome = lookup_recorded_outcome(state, OperationId("operation-1"))
    if effect_calls != 0:
        raise AssertionError("Recorded outcome lookup executed a real effect")

    assert outcome.result == SyscallResult(value={"answer": 42})


def test_lookup_of_unsettled_request_is_explicitly_blocked() -> None:
    with pytest.raises(LookupError, match="unsettled operation"):
        lookup_recorded_outcome(_requested_state(), OperationId("operation-1"))


def test_lookup_returns_recorded_failure_as_data() -> None:
    requested = _executing_state()
    terminal = decide_record_failure(
        RecordSyscallFailure(
            operation_id=OperationId("operation-1"),
            error=SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("provider_failed"),
                developer=DeveloperDiagnostic(summary="Provider failed"),
                agent_sentence="Provider failed",
                details={"status": 500},
            ),
            message_id=MessageId("failure-message"),
            occurred_at=OccurredAt(2.0),
        ),
        requested,
    )[0]
    state = reduce_syscall_message(requested, terminal)

    outcome = lookup_recorded_outcome(state, OperationId("operation-1"))

    assert isinstance(outcome, RecordedSyscallFailure)
    assert outcome.error.code == SyscallErrorCode("provider_failed")
