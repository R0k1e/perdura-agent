from __future__ import annotations

import pytest
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import Message, MessageAuthority
from perdura.kernel.syscall.commands import (
    OperationEnd,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    decide_record_request,
    operation_stages,
)
from perdura.kernel.syscall.messages import (
    SYSCALL_CANCELLED,
    SYSCALL_FAILED,
    SYSCALL_OUTCOME_UNKNOWN,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    SYSCALL_TIMED_OUT,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from pydantic import ValidationError


def _request_command() -> RecordSyscallRequest:
    return RecordSyscallRequest(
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
        message_id=MessageId("request-message"),
        occurred_at=OccurredAt(1.0),
        deadline_at=OccurredAt(30.0),
    )


def _whole_call(end: OperationEnd) -> tuple[Message, ...]:
    write = RecordOperation(
        operation_id=OperationId("operation-1"),
        occurred_at=OccurredAt(2.0),
        request=_request_command(),
        started=RecordSyscallExecutionStarted(
            operation_id=OperationId("operation-1"),
            message_id=MessageId("execution-message"),
            occurred_at=OccurredAt(1.5),
        ),
        end=end,
        end_message_id=MessageId("end-message"),
    )
    return tuple(message for message, _ in operation_stages(write, None))


def _error() -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("provider_failed"),
        developer=DeveloperDiagnostic(summary="Provider failed"),
        agent_sentence="Provider failed",
        details={"status": 500},
    )


def test_commands_emit_request_then_terminal_with_exact_causality() -> None:
    request_message, _, success_message = _whole_call(
        OperationEnd(
            outcome=OperationOutcome.SUCCEEDED,
            result=SyscallResult(value={"exit_code": 0}),
        )
    )

    assert request_message.meta.name == SYSCALL_REQUESTED
    assert success_message.meta.name == SYSCALL_SUCCEEDED
    assert success_message.meta.caused_by == request_message.meta.id


def test_request_requires_active_run_step() -> None:
    with pytest.raises(ValueError, match="active Step, Code, or Event origin"):
        decide_record_request(_request_command(), origin_is_active=False)


def test_request_rejects_empty_run_identity_at_input_boundary() -> None:
    values = _request_command().model_dump(mode="python")
    values["run_id"] = " "

    with pytest.raises(ValidationError, match="non-empty RunId"):
        RecordSyscallRequest.model_validate(values)


@pytest.mark.parametrize(
    ("outcome", "name"),
    (
        (OperationOutcome.FAILED, SYSCALL_FAILED),
        (OperationOutcome.CANCELLED, SYSCALL_CANCELLED),
        (OperationOutcome.TIMED_OUT, SYSCALL_TIMED_OUT),
        (OperationOutcome.OUTCOME_UNKNOWN, SYSCALL_OUTCOME_UNKNOWN),
    ),
)
def test_every_non_success_terminal_states_its_own_fact(
    outcome: OperationOutcome, name
) -> None:
    request_message, _, terminal = _whole_call(
        OperationEnd(outcome=outcome, error=_error())
    )

    assert terminal.meta.name == name
    assert terminal.meta.caused_by == request_message.meta.id
