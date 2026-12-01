"""Operation arguments retained for both file-write recording boundaries."""

from perdura.abi.execution.file_write_capture import CapturedFileWrite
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


__all__ = ["captured_write_arguments"]
