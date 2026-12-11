"""Step exits that settle many captured file reads into one Context's history."""

from __future__ import annotations

from perdura.abi.execution.file_read_capture import (
    FILE_READ_OP_OPEN_READ,
    CapturedFileRead,
)
from perdura.abi.execution.syscall import StepOperationOrigin
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.operation.records import NativeOperationState
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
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


def settle_reads(
    operations: NativeOperationState, *, step: int, count: int
) -> NativeOperationState:
    """Settle one Step exit's `count` captured reads into `operations`."""

    return captured_reads(step, count).settle(
        operations,
        context_id=CAPTURE_CONTEXT,
        run_id=CAPTURE_RUN,
        origin=StepOperationOrigin(step_id=capture_step(step)),
        anchor=MessageMeta(
            name=parse_message_name("run.step_exit_recorded"),
            id=MessageId(f"exit-{step}"),
            at=OccurredAt(float(step)),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("capture-history"),
            ),
        ),
    )


def settled_history(*, steps: int, reads_per_step: int) -> NativeOperationState:
    """A Context history of `steps` Step exits, each settling its reads."""

    operations = NativeOperationState()
    for step in range(steps):
        operations = settle_reads(operations, step=step, count=reads_per_step)
    return operations


__all__ = [
    "CAPTURE_CONTEXT",
    "CAPTURE_RUN",
    "capture_step",
    "captured_reads",
    "settle_reads",
    "settled_history",
]
