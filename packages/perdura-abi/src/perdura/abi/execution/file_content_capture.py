"""Bounded whole-file byte identity and text presentation for write capture.

Cost: bounded to `threshold_bytes` per side (before/after) per captured write --
one `stat` plus, when the file is a regular file at or under the threshold, one
read of at most `threshold_bytes` bytes. A write above the threshold pays only
the `stat` call before refusing capture. This is the "strictly cheaper than any
reconstruction" cost: the
interception point already holds the before/after content in hand (already
open, or about to be replaced), so capture never re-reads the whole workdir --
only the one path a write already touched, twice (once before, once after).
"""

from __future__ import annotations

import os
import stat as stat_module
from collections.abc import Callable
from typing import IO

from perdura.abi.execution.file_write_capture import WriteContentCaptureStatus
from perdura.primitive.hash import sha256_hex_bytes
from pydantic import BaseModel, ConfigDict

# 1 MiB. Configurable; threaded from
# `SecurityConfig.write_capture_threshold_bytes` through the sandbox bootstrap
# config into `patches.py`.
DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES = 1024 * 1024

RealStat = Callable[[str], os.stat_result]
RealOpen = Callable[..., IO[bytes]]


class FileContentCapture(BaseModel):
    """Bounded byte identity and independent whole-file text presentation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: WriteContentCaptureStatus
    text: str | None = None
    sha256: str | None = None


def capture_file_content(
    path: str,
    *,
    threshold_bytes: int,
    real_open: RealOpen,
    real_stat: RealStat,
) -> FileContentCapture:
    """Read bounded bytes once, preserving identity independently of decoding.

    Takes the caller's *real* (pre-patch) `open`/`stat` so this never re-enters
    the sandbox confinement check or a patched syscall: the caller already
    confined and resolved `path` before calling this.

    Never raises for an ordinary filesystem condition (missing path, directory,
    oversized file, non-UTF-8 content) -- those are the modeled outcome classes,
    not errors. An unexpected `OSError` reading a path `stat` already proved
    exists (e.g. removed between the two calls) is treated as `ABSENT`, itself
    the accurate captured fact of that race, not an unfilterable exception
    surfacing into agent-visible sandbox control flow.
    """

    try:
        info = real_stat(path)
    except OSError:
        return FileContentCapture(status=WriteContentCaptureStatus.ABSENT)
    if not stat_module.S_ISREG(info.st_mode):
        return FileContentCapture(status=WriteContentCaptureStatus.NOT_A_REGULAR_FILE)
    if info.st_size > threshold_bytes:
        return FileContentCapture(status=WriteContentCaptureStatus.OVER_THRESHOLD)
    try:
        handle = real_open(path, "rb")
        try:
            raw = handle.read(threshold_bytes + 1)
        finally:
            handle.close()
    except OSError:
        return FileContentCapture(status=WriteContentCaptureStatus.ABSENT)
    if len(raw) > threshold_bytes:
        return FileContentCapture(status=WriteContentCaptureStatus.OVER_THRESHOLD)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return FileContentCapture(
            status=WriteContentCaptureStatus.NOT_UTF8, sha256=sha256_hex_bytes(raw)
        )
    return FileContentCapture(
        status=WriteContentCaptureStatus.CAPTURED,
        text=text,
        sha256=sha256_hex_bytes(raw),
    )


__all__ = [
    "DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES",
    "FileContentCapture",
    "capture_file_content",
]
