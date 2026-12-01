"""Typed write-operation capture: whole-file before/after content.

The sandbox's Python monkey-patch interception layer
(`perdura.infra.runtime.sandbox.patches`) is the only place that ever holds both
the before-content and the after-content of an in-place write at the same
moment -- an in-place write overwrites its own predecessor, so no later read
can recover it. `CapturedFileWrite` is the wire-shaped, JSON-safe record that
crosses the sandbox-to-Host boundary and is then landed in the existing
Operation authority as a `SyscallRequest`/`SyscallResult` pair -- never a
second ledger. A still-pending entry crosses at most once, with
the Step's own `exec_result`. An already-resolved entry ordinarily crosses
there too, but may instead cross earlier, riding a `syscall_request` message
the Step is already sending -- narrowly so a
hard-cancelled Step can still report a write it had already finished before
the kill. Either way it lands exactly once: an entry already carried early is
excluded from the later `exec_result` flush, so the two paths are mutually
exclusive per entry, not a duplicate crossing.

Three distinct outcome classes, per side (before/after), never conflated:
`CAPTURED` (real text), `ABSENT` (a genuine null -- no prior file, or the file
no longer exists after the write), and the two bounded refusals
`OVER_THRESHOLD`/`NOT_UTF8` (content existed but could not be captured) plus
`NOT_A_REGULAR_FILE` (a directory, for `_sandboxed_rmdir`/`_sandboxed_rmtree`).
`ABSENT` must never collapse into `OVER_THRESHOLD`/`NOT_UTF8`: the downstream
whole-file Diff projection maps only a genuine `ABSENT` before-state to
`old_text: None`.
"""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.primitive.identities import OperationId
from pydantic import BaseModel, ConfigDict, Field

# The write-operation names the W3c interception layer emits. `_FILE_WRITE_OPS`
# in `perdura.kernel.vfs.policy.access_policy` is composed of exactly these: the
# `file.replace` kernel op that used to be the sole recorded write path is
# deleted, so this frozenset is now the complete write-classification set.
FILE_WRITE_OP_OPEN_WRITE = "file.write"
FILE_WRITE_OP_UNLINK = "file.unlink"
FILE_WRITE_OP_RENAME = "file.rename"
FILE_WRITE_OP_OS_REPLACE = "file.os_replace"
FILE_WRITE_OP_RMDIR = "file.rmdir"
FILE_WRITE_OP_RMTREE = "file.rmtree"
FILE_WRITE_OP_OS_TRUNCATE = "file.os_truncate"

CAPTURED_FILE_WRITE_OPS = frozenset(
    {
        FILE_WRITE_OP_OPEN_WRITE,
        FILE_WRITE_OP_UNLINK,
        FILE_WRITE_OP_RENAME,
        FILE_WRITE_OP_OS_REPLACE,
        FILE_WRITE_OP_RMDIR,
        FILE_WRITE_OP_RMTREE,
        FILE_WRITE_OP_OS_TRUNCATE,
    }
)


@unique
class WriteContentCaptureStatus(StrEnum):
    """Why a captured write's before/after side does or does not carry text.

    Applies independently to the before side and the after side of one
    `CapturedFileWrite`. `ABSENT` is a genuine fact (no prior file; or the
    path no longer names a file after the write) and is never used to stand
    in for a capture failure -- `OVER_THRESHOLD`/`NOT_UTF8` name that
    separately, so "no prior file" stays distinguishable from "before-content
    could not be captured".
    """

    CAPTURED = "captured"
    ABSENT = "absent"
    OVER_THRESHOLD = "over_threshold"
    NOT_UTF8 = "not_utf8"
    NOT_A_REGULAR_FILE = "not_a_regular_file"


class GroundedWriteGrant(BaseModel):
    """One known canonical path/byte version in the next Step projection."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    sha256: str = Field(min_length=64, max_length=64)


class CapturedFileWrite(BaseModel):
    """One whole-file write fact captured at a `_sandboxed_*` interception point.

    Wire-shaped and JSON-safe: this is exactly what crosses the sandbox's
    `exec_result` message, or an earlier `syscall_request` once resolved,
    and is later projected into `SyscallRequest.arguments`
    (`before_status`/`before_text`/`after_status`/`after_text`/`path`) for the
    Operation authority entry this write becomes. `operation_id` is minted
    sandbox-side by `SandboxProcessContext.next_operation_id()`, the same
    per-Step ordinal authority live syscalls already use.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    op_name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    before_status: WriteContentCaptureStatus
    before_text: str | None = None
    # Raw byte identity is independent of UTF-8 diff presentation.
    before_sha256: str | None = None
    # None only while a write is pending resolution (an open()/os.open() write
    # in progress); every entry flushed to the Host has a concrete status.
    after_status: WriteContentCaptureStatus | None = None
    after_text: str | None = None
    after_sha256: str | None = None

    def resolved(self) -> bool:
        return self.after_status is not None


@unique
class CapturedFileChangeKind(StrEnum):
    """Which of two captured-write projection classes one recorded change is.

    Lives here so a Kernel projection can build the same shape without
    importing `perdura.app` -- an import the architecture DAG forbids
    (`[tool.importlinter.contracts]` "Exact DAG: kernel imports only approved
    owners" in `pyproject.toml`). `perdura.app.file_diffs` re-exports these
    three names.
    """

    # Whole-file before/after content is known; `CapturedFileChange.diff` is set.
    DIFF = "diff"
    # A recorded write happened (direction WRITE, an Operation exists) but
    # cannot be represented as a whole-file Diff: binary/non-UTF-8 content,
    # a write above the capture threshold, a deletion (no after-content), or
    # a record that carries no whole-file capture shape at all. Never a
    # fabricated or lossily-decoded `diff`.
    CHANGE_NO_DIFF = "change_no_diff"


class WholeFileDiff(BaseModel):
    """Whole-file before and after text of one captured write.

    `old_text` is `None` only when the captured write's before-state is a
    genuine "no prior file" (never a stand-in for "unknown").
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    new_text: str
    old_text: str | None


class CapturedFileChange(BaseModel):
    """One path's classified change fact; a `WholeFileDiff` only sometimes.

    `operation_ids` is the recorded Operation(s) this change fact is a
    projection of. `no_diff_reason` is set only for `CHANGE_NO_DIFF`: the
    `WriteContentCaptureStatus` responsible, or `None` for a record its
    producer does not recognize. Always `None` for `DIFF`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    kind: CapturedFileChangeKind
    diff: WholeFileDiff | None = None
    no_diff_reason: WriteContentCaptureStatus | None = None
    operation_ids: tuple[OperationId, ...] = ()


__all__ = [
    "CAPTURED_FILE_WRITE_OPS",
    "FILE_WRITE_OP_OPEN_WRITE",
    "FILE_WRITE_OP_OS_REPLACE",
    "FILE_WRITE_OP_OS_TRUNCATE",
    "FILE_WRITE_OP_RENAME",
    "FILE_WRITE_OP_RMDIR",
    "FILE_WRITE_OP_RMTREE",
    "FILE_WRITE_OP_UNLINK",
    "CapturedFileChange",
    "CapturedFileChangeKind",
    "CapturedFileWrite",
    "GroundedWriteGrant",
    "WholeFileDiff",
    "WriteContentCaptureStatus",
]
