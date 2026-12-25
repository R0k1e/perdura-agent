"""The file reads one Step's code made."""

from __future__ import annotations

from perdura.abi.execution.file_read_capture import (
    FILE_READ_OP_OPEN_READ,
    CapturedFileRead,
)
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.primitive.identities import (
    ContextId,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.operation_identity import derive_operation_id

CAPTURE_CONTEXT = ContextId("capture-context")
CAPTURE_RUN = RunId("capture-run")


def capture_step(index: int) -> StepId:
    return StepId(f"{CAPTURE_RUN}:step-{index}")


def captured_reads(step: int, count: int) -> CapturedFileOperations:
    """`count` whole-file reads one Step's code made."""

    step_id = capture_step(step)
    return CapturedFileOperations(
        writes=(),
        reads=tuple(
            CapturedFileRead(
                operation_id=OperationId(
                    derive_operation_id(
                        step_id=str(step_id), operation_ordinal=ordinal + 1
                    )
                ),
                op_name=FILE_READ_OP_OPEN_READ,
                path=f"/workspace/{step}/file-{ordinal}.txt",
                content_hash=f"{ordinal:064x}",
                byte_size=ordinal,
            )
            for ordinal in range(count)
        ),
    )


__all__ = [
    "CAPTURE_CONTEXT",
    "CAPTURE_RUN",
    "capture_step",
    "captured_reads",
]
