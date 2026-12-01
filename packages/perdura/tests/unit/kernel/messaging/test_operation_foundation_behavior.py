from __future__ import annotations

from perdura.abi.execution.syscall import (
    StepOperationOrigin,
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
    RecordSyscallRequest,
    RecordSyscallSuccess,
    decide_record_execution_started,
    decide_record_request,
    decide_record_success,
)
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.kernel.syscall.outcome_lookup import lookup_recorded_outcome
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.operation_identity import derive_operation_id


def test_operation_identity_is_stable_for_step_and_ordinal() -> None:
    first = derive_operation_id(step_id="step-1", operation_ordinal=2)
    second = derive_operation_id(step_id="step-1", operation_ordinal=2)
    different_ordinal = derive_operation_id(step_id="step-1", operation_ordinal=3)

    assert first == second
    assert first != different_ordinal


def test_recorded_terminal_outcome_is_read_without_external_execution() -> None:
    request_messages = decide_record_request(
        RecordSyscallRequest(
            host_handle_source_operation_id=None,
            operation_id=OperationId("op-1"),
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            origin=StepOperationOrigin(step_id=StepId("step-1")),
            request=SyscallRequest(
                name=SyscallName("clock.read"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            message_id=MessageId("request"),
            occurred_at=OccurredAt(1.0),
            deadline_at=OccurredAt(30.0),
        ),
        origin_is_active=True,
    )
    state = reduce_syscall_message(OperationState(), request_messages[0])
    execution_messages = decide_record_execution_started(
        RecordSyscallExecutionStarted(
            operation_id=OperationId("op-1"),
            message_id=MessageId("execution-started"),
            occurred_at=OccurredAt(1.5),
        ),
        state,
    )
    state = reduce_syscall_message(state, execution_messages[0])
    terminal_messages = decide_record_success(
        RecordSyscallSuccess(
            operation_id=OperationId("op-1"),
            result=SyscallResult(value={"epoch": 42}),
            message_id=MessageId("terminal"),
            occurred_at=OccurredAt(2.0),
        ),
        state,
    )
    state = reduce_syscall_message(state, terminal_messages[0])
    # The lookup returns only the committed value. No executor is supplied or
    # called by this public operation, so a real effect cannot be fired.
    outcome = lookup_recorded_outcome(state, OperationId("op-1"))

    assert outcome.result == SyscallResult(value={"epoch": 42})
