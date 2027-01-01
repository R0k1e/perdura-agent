"""The one extraction of recorded filesystem requests from Operations."""

from collections.abc import Iterable, Iterator

from perdura.abi.execution.syscall import OperationRecord
from perdura.kernel.vfs.policy.access_policy import (
    FileOperationDirection,
    file_operation_direction,
    recorded_file_path,
)


def recorded_file_operations(
    operations: Iterable[OperationRecord],
) -> Iterator[tuple[OperationRecord, str, FileOperationDirection | None]]:
    """Yield the file requests among these Operations, in the order given."""

    for operation in operations:
        path = recorded_file_path(operation.request)
        if path is None:
            continue
        yield operation, path, file_operation_direction(str(operation.request.name))
