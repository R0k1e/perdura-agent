"""Canonical Step-to-Operation extraction of recorded filesystem requests."""

from collections.abc import Iterator
from typing import Protocol

from perdura.abi.execution.syscall import OperationRecord, OperationState
from perdura.kernel.vfs.policy.access_policy import (
    FileOperationDirection,
    file_operation_direction,
    recorded_file_path,
)
from perdura.primitive.identities import StepId


class OperationHistory(Protocol):
    @property
    def operations(self) -> OperationState: ...


def step_recorded_file_operations(
    state: OperationHistory,
    step_id: StepId,
) -> Iterator[tuple[OperationRecord, str, FileOperationDirection | None]]:
    """Yield complete recorded file requests for one Step in log order."""

    for operation in state.operations.submitted_by_step(step_id):
        path = recorded_file_path(operation.request)
        if path is None:
            continue
        yield operation, path, file_operation_direction(str(operation.request.name))
