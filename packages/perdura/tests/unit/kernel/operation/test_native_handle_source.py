"""Native request producers retain Handle origin without exposing it publicly."""

from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallRequest,
)
from perdura.primitive.identities import MessageId, OccurredAt, OperationId


def _request(
    source: NativeOperationRecord, identity: str, *, names: OperationId
) -> RecordSyscallRequest:
    return RecordSyscallRequest(
        operation_id=OperationId(identity),
        context_id=source.context_id,
        run_id=None,
        origin=source.origin,
        request=SyscallRequest(
            name=SyscallName("mcp.call"),
            result_authority=MessageAuthority.RUNTIME,
            tool_name=None,
            invocation_key=None,
            arguments={},
        ),
        message_id=MessageId(f"{identity}:requested"),
        occurred_at=OccurredAt(3.0),
        deadline_at=None,
        host_handle_source_operation_id=names,
    )


async def _calling(context: LivedContext) -> NativeOperationRecord:
    return await context.calls(await context.runs("code"), "mcp.call", {})


async def test_host_handle_source_survives_native_command_message_and_record(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    source = await _calling(context)
    assert isinstance(source.origin, CodeRunOperationOrigin)

    request = _request(source, "produced-handle", names=source.operation_id)
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=request.operation_id,
            occurred_at=request.occurred_at,
            request=request,
        ),
    )

    fact = await context.message(MessageId("produced-handle:requested"))
    assert getattr(fact.data, "host_handle_source_operation_id", None) == (
        source.operation_id
    )
    assert (
        await context.call(source.operation_id)
    ).host_handle_source_operation_id is (None)
    target = await context.call(request.operation_id)
    assert target.host_handle_source_operation_id == source.operation_id
    assert "host_handle_source_operation_id" not in target.public_record().model_dump()
    await context.close()


async def test_a_host_handle_cannot_name_itself_as_its_invoking_source(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    source = await _calling(context)

    with pytest.raises(ValueError, match="distinct invoking execution operation"):
        _request(source, "same-operation", names=OperationId("same-operation"))
    await context.close()
