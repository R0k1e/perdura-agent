"""Settled file captures carried in an execution fact."""

from typing import Self

from perdura.abi.execution.file_read_capture import (
    CAPTURED_FILE_READ_OPS,
    FILE_READ_OPERATION,
    CapturedFileRead,
    CapturedSourceReads,
)
from perdura.abi.execution.file_write_capture import (
    CAPTURED_FILE_WRITE_OPS,
    CapturedFileWrite,
)
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    OperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import MessageAuthority, MessageMeta
from perdura.kernel.execution.captured_write_messages import captured_write_arguments
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.primitive.identities import ContextId, OperationId, RunId
from pydantic import BaseModel, ConfigDict, model_validator


class CapturedFileOperations(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    writes: tuple[CapturedFileWrite, ...]
    reads: tuple[CapturedFileRead, ...]

    @model_validator(mode="after")
    def validate_captures(self) -> Self:
        if not self.writes and not self.reads:
            raise ValueError("A file capture requires one or more file operations")
        if any(
            write.op_name not in CAPTURED_FILE_WRITE_OPS or not write.resolved()
            for write in self.writes
        ) or any(read.op_name not in CAPTURED_FILE_READ_OPS for read in self.reads):
            raise ValueError("A file capture requires resolved file operations")
        return self

    def settle(
        self,
        operations: NativeOperationState,
        *,
        context_id: ContextId,
        run_id: RunId | None,
        origin: OperationOrigin,
        anchor: MessageMeta,
    ) -> NativeOperationState:
        return operations.append_many(
            self.records(
                context_id=context_id, run_id=run_id, origin=origin, anchor=anchor
            )
        )

    def records(
        self,
        *,
        context_id: ContextId,
        run_id: RunId | None,
        origin: OperationOrigin,
        anchor: MessageMeta,
    ) -> tuple[NativeOperationRecord, ...]:
        """One finished Operation for each captured file."""

        return tuple(
            _settled_record(
                capture.operation_id,
                SyscallRequest(
                    name=SyscallName(capture.op_name),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments=_arguments(capture),
                ),
                context_id=context_id,
                run_id=run_id,
                origin=origin,
                anchor=anchor,
            )
            for capture in (*self.writes, *self.reads)
        )


def _settled_record(
    operation_id: OperationId,
    request: SyscallRequest,
    *,
    context_id: ContextId,
    run_id: RunId | None,
    origin: OperationOrigin,
    anchor: MessageMeta,
    sources: tuple[SourceRead, ...] = (),
) -> NativeOperationRecord:
    """One finished Operation, recorded by the fact that ends its Step or CodeRun."""

    return NativeOperationRecord(
        operation_id=operation_id,
        context_id=context_id,
        run_id=run_id,
        origin=origin,
        request=request,
        request_message_id=anchor.id,
        requested_at=anchor.at,
        deadline_at=None,
        host_handle_source_operation_id=None,
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=anchor.id,
        terminal_at=anchor.at,
        result=SyscallResult(value={}),
        sources=sources,
    )


def source_reads_request(captured: CapturedSourceReads) -> SyscallRequest:
    """The request of the Operation that records one CodeRun's file reads."""

    return SyscallRequest(
        name=FILE_READ_OPERATION,
        result_authority=MessageAuthority.RUNTIME,
        arguments={"files": len({read.source for read in captured.reads})},
    )


def with_source_reads(
    operations: NativeOperationState,
    captured: CapturedSourceReads,
    *,
    context_id: ContextId,
    origin: OperationOrigin,
    anchor: MessageMeta,
) -> NativeOperationState:
    """The ledger with the reads a CodeRun's settlement carried."""

    return operations.append_many(
        (
            source_reads_record(
                captured, context_id=context_id, origin=origin, anchor=anchor
            ),
        )
    )


def source_reads_record(
    captured: CapturedSourceReads,
    *,
    context_id: ContextId,
    origin: OperationOrigin,
    anchor: MessageMeta,
) -> NativeOperationRecord:
    """The Operation that records one CodeRun's file reads."""

    return _settled_record(
        captured.operation_id,
        source_reads_request(captured),
        context_id=context_id,
        run_id=None,
        origin=origin,
        anchor=anchor,
        sources=captured.reads,
    )


def _arguments(capture: CapturedFileWrite | CapturedFileRead) -> dict[str, JsonValue]:
    if isinstance(capture, CapturedFileWrite):
        return captured_write_arguments(capture)
    return {
        "path": capture.path,
        "content_hash": capture.content_hash,
        "byte_size": capture.byte_size,
    }
