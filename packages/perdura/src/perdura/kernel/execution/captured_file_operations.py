"""Settled file captures carried in an execution fact."""

from collections.abc import Iterable
from typing import NamedTuple, Self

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
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId, MessageId, OperationId, RunId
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


class SettledFiles(NamedTuple):
    """The files an execution reported when it ended."""

    source_reads: CapturedSourceReads | None
    captured_files: CapturedFileOperations | None


def files_settled_by(
    operations: Iterable[NativeOperationRecord], settled: MessageId
) -> SettledFiles:
    """What was reported with this fact, read back from the Operations it made."""

    source_reads = None
    writes: list[CapturedFileWrite] = []
    reads: list[CapturedFileRead] = []
    for operation in operations:
        if operation.request_message_id != settled:
            continue
        if operation.sources:
            source_reads = CapturedSourceReads(
                operation_id=operation.operation_id, reads=operation.sources
            )
            continue
        name, arguments = str(operation.request.name), operation.request.arguments
        if not isinstance(arguments, dict):
            raise ValueError(
                "A captured file has no arguments; "
                f"operation_id={operation.operation_id!r}"
            )
        capture = {
            "operation_id": operation.operation_id,
            "op_name": name,
            **arguments,
        }
        if name in CAPTURED_FILE_WRITE_OPS:
            writes.append(CapturedFileWrite.model_validate(capture))
        else:
            reads.append(CapturedFileRead.model_validate(capture))
    return SettledFiles(
        source_reads,
        CapturedFileOperations(writes=tuple(writes), reads=tuple(reads))
        if writes or reads
        else None,
    )


def _arguments(capture: CapturedFileWrite | CapturedFileRead) -> dict[str, JsonValue]:
    if isinstance(capture, CapturedFileWrite):
        return captured_write_arguments(capture)
    return {
        "path": capture.path,
        "content_hash": capture.content_hash,
        "structured": capture.structured,
        "byte_size": capture.byte_size,
    }
