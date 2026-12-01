from __future__ import annotations

import pytest
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_name import parse_message_name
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
from perdura.kernel.syscall.messages import (
    SYSCALL_FAILED,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    reduce_syscall_message,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
    StepId,
)
from pydantic import BaseModel, ConfigDict, ValidationError


class _VisibleSuccess(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    result: SyscallResult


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


def _executing_state(requested: OperationState) -> OperationState:
    execution_message = decide_record_execution_started(
        RecordSyscallExecutionStarted(
            operation_id=OperationId("operation-1"),
            message_id=MessageId("execution-message"),
            occurred_at=OccurredAt(1.5),
        ),
        requested,
    )[0]
    return reduce_syscall_message(requested, execution_message)


def test_commands_emit_request_then_terminal_with_exact_causality() -> None:
    request_message = decide_record_request(_request_command(), origin_is_active=True)[
        0
    ]
    requested = reduce_syscall_message(OperationState(), request_message)
    success_message = decide_record_success(
        RecordSyscallSuccess(
            operation_id=OperationId("operation-1"),
            result=SyscallResult(value={"exit_code": 0}),
            message_id=MessageId("success-message"),
            occurred_at=OccurredAt(2.0),
        ),
        _executing_state(requested),
    )[0]

    assert request_message.meta.name == SYSCALL_REQUESTED
    assert success_message.meta.name == SYSCALL_SUCCEEDED
    assert success_message.meta.caused_by == request_message.meta.id


def test_visible_success_is_atomic_and_caused_by_internal_terminal() -> None:
    request_message = decide_record_request(_request_command(), origin_is_active=True)[
        0
    ]
    requested = reduce_syscall_message(OperationState(), request_message)
    result = SyscallResult(value={"exit_code": 0})
    payload = _VisibleSuccess(operation_id=OperationId("operation-1"), result=result)
    internal, visible = decide_record_success(
        RecordSyscallSuccess(
            operation_id=OperationId("operation-1"),
            result=result,
            message_id=MessageId("success-message"),
            occurred_at=OccurredAt(2.0),
            visible_name=parse_message_name("plugin.shell.tool_result"),
            visible_schema_version=SchemaVersion(1),
            visible_message_id=MessageId("visible-message"),
            visible_payload=payload.model_dump(mode="json"),
        ),
        _executing_state(requested),
        visible_payload=payload,
    )

    assert internal.meta.name == SYSCALL_SUCCEEDED
    assert visible.meta.caused_by == internal.meta.id
    assert visible.data == payload


def test_request_requires_active_run_step() -> None:
    with pytest.raises(ValueError, match="active Step, Code, or Event origin"):
        decide_record_request(_request_command(), origin_is_active=False)


def test_request_rejects_empty_run_identity_at_input_boundary() -> None:
    values = _request_command().model_dump(mode="python")
    values["run_id"] = " "

    with pytest.raises(ValidationError, match="non-empty RunId"):
        RecordSyscallRequest.model_validate(values)


def test_failure_command_is_the_terminal_reconciliation_mechanism() -> None:
    request_message = decide_record_request(_request_command(), origin_is_active=True)[
        0
    ]
    requested = reduce_syscall_message(OperationState(), request_message)
    failure_message = decide_record_failure(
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
        _executing_state(requested),
    )[0]

    assert failure_message.meta.name == SYSCALL_FAILED
    assert failure_message.meta.caused_by == MessageId("request-message")
