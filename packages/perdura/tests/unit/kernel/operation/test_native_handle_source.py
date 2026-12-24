"""Native request producers retain Handle origin without exposing it publicly."""

import pytest
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.syscall.commands import (
    RecordSyscallRequest,
    decide_record_request,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.kernel.syscall.messages import SyscallRequested, reduce_syscall_message
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)


def _request(
    operation_id: OperationId, *, source: OperationId | None
) -> RecordSyscallRequest:
    command_id = derive_syscall_command_id(operation_id, "request")
    return RecordSyscallRequest(
        operation_id=operation_id,
        context_id=ContextId("owner"),
        run_id=RunId("run"),
        origin=StepOperationOrigin(step_id=StepId("step")),
        request=SyscallRequest(
            name=SyscallName("mcp.call"),
            result_authority=MessageAuthority.RUNTIME,
            tool_name=None,
            invocation_key=None,
            arguments={},
        ),
        message_id=derive_message_id(command_id, 0),
        occurred_at=OccurredAt(1.0),
        deadline_at=None,
        host_handle_source_operation_id=source,
    )


def test_host_handle_source_survives_native_command_message_and_record() -> None:
    source_id = OperationId("invoking-operation")
    (source_message,) = decide_record_request(
        _request(source_id, source=None), origin_is_active=True
    )
    state = reduce_syscall_message(NativeOperationState(), source_message)
    target_id = OperationId("produced-handle")
    (target_message,) = decide_record_request(
        _request(target_id, source=source_id), origin_is_active=True
    )
    payload = SyscallRequested.model_validate(target_message.data)
    restored = SyscallRequested.model_validate_json(payload.model_dump_json())
    assert restored.host_handle_source_operation_id == source_id
    state = reduce_syscall_message(state, target_message)
    assert state.require(source_id).host_handle_source_operation_id is None
    target = state.require(target_id)
    assert target.host_handle_source_operation_id == source_id
    assert "host_handle_source_operation_id" not in target.public_record().model_dump()


def test_a_host_handle_cannot_name_itself_as_its_invoking_source() -> None:
    operation_id = OperationId("same-operation")
    with pytest.raises(ValueError, match="distinct invoking execution operation"):
        _request(operation_id, source=operation_id)
