"""Canonical operations retain the precise native invocation owner."""

from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.syscall.commands import RecordSyscallRequest, decide_record_request
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)


def test_operation_request_commits_context_and_run_without_reinterpreting_ids():
    request = RecordSyscallRequest(
        host_handle_source_operation_id=None,
        context_id=ContextId("context/opaque"),
        run_id=RunId(" run/opaque "),
        operation_id=OperationId("operation"),
        origin=StepOperationOrigin(step_id=StepId("step")),
        request=SyscallRequest(
            name="context.read", result_authority=MessageAuthority.RUNTIME, arguments={}
        ),
        message_id=MessageId("requested"),
        occurred_at=OccurredAt(1),
        deadline_at=None,
    )
    (fact,) = decide_record_request(request, origin_is_active=True)
    operations = reduce_syscall_message(OperationState(), fact)
    record = operations.require(request.operation_id)
    assert record.context_id == request.context_id
    assert record.run_id == RunId(" run/opaque ")
    assert operations.of_run(request.run_id) == (record,)
