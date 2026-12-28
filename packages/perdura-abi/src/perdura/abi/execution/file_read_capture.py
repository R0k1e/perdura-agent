"""Typed read-operation capture: content hash and byte size, not whole-file content.

Extends the same `patches.py` interception points the write-operation
capture (`perdura.abi.execution.file_write_capture`) already
instruments to the read direction.

A read's content survives the read -- it remains on disk, reachable again if
authorized -- so a read-operation record deliberately carries less than a
write-operation record: `path`, a content hash, and a byte size, never
whole-file text. Hashing operates on raw bytes regardless of encoding, so
unlike `WriteContentCaptureStatus`, there is no bounded-refusal outcome class
here: every read produces one complete record.
"""

from __future__ import annotations

import re

from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import SyscallName
from perdura.primitive.identities import OperationId
from pydantic import BaseModel, ConfigDict, Field

# The read-operation name the interception layer emits. A single name covers
# both `_sandboxed_open` and `_sandboxed_os_open`, mirroring how
# `FILE_WRITE_OP_OPEN_WRITE` covers both write-side entry points.
FILE_READ_OP_OPEN_READ = "file.read"

CAPTURED_FILE_READ_OPS = frozenset({FILE_READ_OP_OPEN_READ})


class CapturedFileRead(BaseModel):
    """One whole-file read fact captured at a `_sandboxed_*` interception point.

    Wire-shaped and JSON-safe: this is exactly what crosses the sandbox's
    `exec_result` message and is later projected into `SyscallRequest.
    arguments` (`path`/`content_hash`/`byte_size`) for the Operation
    authority entry this read becomes. `operation_id` is minted sandbox-side
    by `SandboxProcessContext.next_operation_id()`, the same per-Step ordinal
    authority live syscalls and write captures already use.

    Unlike `CapturedFileWrite`, there is no pending/resolved split: a read's
    whole record is known the moment it is taken, so every entry reaching
    the Host is already complete.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    op_name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    content_hash: str = Field(min_length=1)
    byte_size: int = Field(ge=0)
    structured: bool = Field(default=False, exclude_if=lambda value: not value)


def looks_structured(raw: bytes) -> bool:
    """Recognize nested data, key/value records and delimited rows from a prefix."""
    prefix = raw[:4096].lstrip()
    if not prefix or b"\0" in prefix:
        return False
    if prefix[:1] in b"{[<" or re.match(rb"[^\n:=]{1,128}[:=]\s*\S", prefix):
        return True
    first, _, rest = prefix.partition(b"\n")
    separator = re.search(rb"[,;\t|]", first)
    return separator is not None and separator.group() in rest.partition(b"\n")[0]


# The Operation that records which versions of which files a CodeRun read.
FILE_READ_OPERATION = SyscallName(FILE_READ_OP_OPEN_READ)


class CapturedSourceReads(BaseModel):
    """The files one CodeRun read since it last reported any, as one Operation.

    ``reads`` is in reading order and holds each distinct version of a path
    once, so a CodeRun that reads many files commits one record.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    reads: tuple[SourceRead, ...] = Field(min_length=1)


__all__ = [
    "CAPTURED_FILE_READ_OPS",
    "FILE_READ_OPERATION",
    "FILE_READ_OP_OPEN_READ",
    "CapturedFileRead",
    "CapturedSourceReads",
]
