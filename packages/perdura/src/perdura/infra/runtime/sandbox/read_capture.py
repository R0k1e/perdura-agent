"""Pure whole-file hash+size capture for the read-operation interceptors.

Cost: one whole-file read per captured read -- the interception point does
not yet hold the bytes in hand (unlike a write's before/after, a read has not
happened yet when `open()`/`os.open()` is called), so capture reads the file
once, synchronously, the same way `file_content_capture.capture_file_content` reads a
write's before-content once. Unlike write capture, there is no threshold and
no bounded-refusal outcome class: a hash's cost and stored size are constant
regardless of file size or encoding, which is why reads get hash+size
rather than whole-file content.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import IO

from perdura.abi.execution.file_read_capture import looks_structured
from perdura.primitive.hash import sha256_hex_bytes

RealOpen = Callable[..., IO[bytes]]


def capture_file_read(path: str, *, real_open: RealOpen) -> tuple[str, int, bool]:
    """Read one path's whole-file bytes once: (sha256 hex digest, byte size).

    Takes the caller's *real* (pre-patch) `open`, mirroring
    `file_content_capture.capture_file_content`, so this never re-enters the sandbox
    confinement check or a patched syscall -- the caller already confined and
    resolved `path` before calling this. Hashing operates on raw bytes, so a
    binary or non-UTF-8 file is captured identically to a text one.

    Raises whatever `real_open`/`.read()` raises for a genuine filesystem
    failure (missing path, permission, a race): the caller's own subsequent
    real read of the identical resolved path would raise the same error, so
    this never fabricates or swallows a failure into a placeholder record.
    """

    handle = real_open(path, "rb")
    try:
        raw = handle.read()
    finally:
        handle.close()
    return sha256_hex_bytes(raw), len(raw), looks_structured(raw)


__all__ = ["capture_file_read"]
