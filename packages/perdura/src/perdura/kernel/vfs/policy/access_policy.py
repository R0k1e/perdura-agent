"""Read recorded File operation direction and paths for audit projections."""

from enum import StrEnum, unique

from perdura.abi.execution.file_read_capture import CAPTURED_FILE_READ_OPS
from perdura.abi.execution.file_write_capture import CAPTURED_FILE_WRITE_OPS
from perdura.abi.execution.syscall import SyscallRequest

_FILE_READ_OPS = frozenset({"file.show"}) | CAPTURED_FILE_READ_OPS
_FILE_WRITE_OPS = CAPTURED_FILE_WRITE_OPS


@unique
class FileOperationDirection(StrEnum):
    READ = "read"
    WRITE = "write"


def file_operation_direction(resource_type: str) -> FileOperationDirection | None:
    """Return the one direction recorded file operations expose."""

    if resource_type in _FILE_READ_OPS:
        return FileOperationDirection.READ
    if resource_type in _FILE_WRITE_OPS:
        return FileOperationDirection.WRITE
    return None


def recorded_file_path(request: SyscallRequest) -> str | None:
    """Extract the complete validated file path from one recorded request."""

    if not str(request.name).startswith("file."):
        return None
    if not isinstance(request.arguments, dict):
        return None
    value = (
        request.arguments.get("source_path") or request.arguments.get("path")
        if str(request.name) == "file.show"
        else request.arguments.get("path")
    )
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None
