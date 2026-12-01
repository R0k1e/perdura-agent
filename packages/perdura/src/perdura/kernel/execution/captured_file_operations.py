"""Settled captures carried in the Step exit transaction."""

from typing import Self

from perdura.abi.execution.file_read_capture import (
    CAPTURED_FILE_READ_OPS,
    CapturedFileRead,
)
from perdura.abi.execution.file_write_capture import (
    CAPTURED_FILE_WRITE_OPS,
    CapturedFileWrite,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority, MessageMeta
from perdura.kernel.execution.captured_write_messages import captured_write_arguments
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.primitive.identities import ContextId, RunId
from pydantic import BaseModel, ConfigDict, model_validator


class CapturedFileOperations(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    writes: tuple[CapturedFileWrite, ...]
    reads: tuple[CapturedFileRead, ...]

    @model_validator(mode="after")
    def validate_captures(self) -> Self:
        if not self.writes and not self.reads:
            raise ValueError("Step exit capture requires one or more file operations")
        if any(
            write.op_name not in CAPTURED_FILE_WRITE_OPS or not write.resolved()
            for write in self.writes
        ) or any(read.op_name not in CAPTURED_FILE_READ_OPS for read in self.reads):
            raise ValueError("Step exit capture requires resolved file operations")
        return self

    def settle(
        self,
        operations: NativeOperationState,
        *,
        context_id: ContextId,
        run_id: RunId,
        origin: StepOperationOrigin,
        anchor: MessageMeta,
    ) -> NativeOperationState:
        for capture in (*self.writes, *self.reads):
            arguments = (
                captured_write_arguments(capture)
                if isinstance(capture, CapturedFileWrite)
                else {
                    "path": capture.path,
                    "content_hash": capture.content_hash,
                    "byte_size": capture.byte_size,
                }
            )
            operations = operations.append(
                NativeOperationRecord(
                    operation_id=capture.operation_id,
                    context_id=context_id,
                    run_id=run_id,
                    origin=origin,
                    request=SyscallRequest(
                        name=SyscallName(capture.op_name),
                        result_authority=MessageAuthority.RUNTIME,
                        arguments=arguments,
                    ),
                    request_message_id=anchor.id,
                    requested_at=anchor.at,
                    deadline_at=None,
                    host_handle_source_operation_id=None,
                    phase=OperationPhase.SETTLED,
                    outcome=OperationOutcome.SUCCEEDED,
                    terminal_message_id=anchor.id,
                    terminal_at=anchor.at,
                    result=SyscallResult(value={}),
                )
            )
        return operations
