"""Operation arguments retained for both file-write recording boundaries."""

from perdura.abi.execution.file_write_capture import (
    CAPTURED_FILE_WRITE_OPS,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.json import JsonValue


def captured_write_arguments(capture: CapturedFileWrite) -> dict[str, JsonValue]:
    """Project one resolved `CapturedFileWrite` onto `SyscallRequest.arguments`.

    The single authority for this shape, shared by the once-per-Step bulk
    path below and by `RecordedSandboxSyscallDispatcher.record_resolved_writes`
    (the early-carry path that keeps a killed Step's ledger): both land the identical capture as the
    identical Operation-authority argument shape, so which path a given entry
    took is not observable in what gets recorded.
    """
    if capture.after_status is None:
        raise ValueError(
            "captured_write_messages.captured_write_arguments: capture is not "
            f"resolved; operation_id={capture.operation_id!r} "
            f"path={capture.path!r}"
        )
    return {
        "path": capture.path,
        "before_status": capture.before_status.value,
        "before_text": capture.before_text,
        "before_sha256": capture.before_sha256,
        "after_status": capture.after_status.value,
        "after_text": capture.after_text,
        "after_sha256": capture.after_sha256,
    }


def captured_content_unchanged(
    *,
    before_status: JsonValue,
    before_sha256: JsonValue,
    before_text: JsonValue,
    after_status: JsonValue,
    after_sha256: JsonValue,
    after_text: JsonValue,
) -> bool:
    """Compare the known bytes of a capture's before and after sides.

    Unknown content is not evidence that a file stayed unchanged.
    """
    if isinstance(before_sha256, str) and isinstance(after_sha256, str):
        return before_sha256 == after_sha256
    return (
        before_status == WriteContentCaptureStatus.CAPTURED
        and after_status == WriteContentCaptureStatus.CAPTURED
        and isinstance(before_text, str)
        and before_text == after_text
    )


def captured_file_changes(operations: tuple[OperationRecord, ...]) -> bool:
    """Whether committed captured writes changed any path's final bytes.

    A raw Python write carries no Tool scope. The Operation's retained
    before and after content identities are the evidence of its effect.
    As with Step receipts, compare a path's first before-side with its
    last after-side, so writing a file back to its original bytes does
    not count as progress.
    """
    first_by_path: dict[str, dict[str, JsonValue]] = {}
    last_by_path: dict[str, dict[str, JsonValue]] = {}
    for operation in operations:
        if (
            operation.outcome is not OperationOutcome.SUCCEEDED
            or str(operation.request.name) not in CAPTURED_FILE_WRITE_OPS
        ):
            continue
        arguments = operation.request.arguments
        if not isinstance(arguments, dict):
            continue
        path = arguments.get("path")
        if (
            not isinstance(path, str)
            or not isinstance(arguments.get("before_status"), str)
            or not isinstance(arguments.get("after_status"), str)
        ):
            continue
        first_by_path.setdefault(path, arguments)
        last_by_path[path] = arguments
    return any(
        not captured_content_unchanged(
            before_status=first.get("before_status"),
            before_sha256=first.get("before_sha256"),
            before_text=first.get("before_text"),
            after_status=last_by_path[path].get("after_status"),
            after_sha256=last_by_path[path].get("after_sha256"),
            after_text=last_by_path[path].get("after_text"),
        )
        for path, first in first_by_path.items()
    )


__all__ = [
    "captured_content_unchanged",
    "captured_file_changes",
    "captured_write_arguments",
]
