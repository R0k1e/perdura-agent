"""The whole-file change facts of the writes one CodeRun captured.

A change states a complete file before and after a modification as two
whole-file strings, never a hunk or fragment. Every field is read from a
record committed when the write happened: nothing here stats, walks or reads a
file.

Covered are modifications made through Python execution, which the sandbox's
file interception captures. A write by a subprocess or a C extension is never
observed by that layer and never appears here.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple

from perdura.abi.execution.file_write_capture import (
    CapturedFileChange,
    CapturedFileChangeKind,
    WholeFileDiff,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.long_text import parse_long_text_marker
from perdura.abi.execution.syscall import OperationRecord
from perdura.kernel.operation.file_paths import recorded_file_operations
from perdura.kernel.vfs.policy.access_policy import FileOperationDirection

_CAPTURED = WriteContentCaptureStatus.CAPTURED.value
_ABSENT = WriteContentCaptureStatus.ABSENT.value


class _WholeFileCapture(NamedTuple):
    """Either a representable Diff's `(old_text, new_text)`, or why not.

    `no_diff_reason` is the `WriteContentCaptureStatus` responsible when
    `diff` is `None`, or `None` itself for a record `_whole_file_text` does
    not recognize (a missing or malformed status key) -- never a fabricated
    reason for an unrecognized case.
    """

    diff: tuple[str | None, str] | None
    no_diff_reason: WriteContentCaptureStatus | None


def _status_member(value: object) -> WriteContentCaptureStatus | None:
    """Recover the real enum member a raw capture status string names.

    `None` for anything that is not one of `WriteContentCaptureStatus`'s own
    values -- a missing key, a non-string, or a value this module's capture
    format does not define. Never a guessed or invented member.
    """

    if not isinstance(value, str):
        return None
    try:
        return WriteContentCaptureStatus(value)
    except ValueError:
        return None


def _why_no_text(status: object, text: object) -> WriteContentCaptureStatus | None:
    """Why one side of a recorded write has no text here.

    A record keeps a long text apart and holds a marker in its place: such a
    side was captured, and is too long to compare.
    """

    if status != _CAPTURED:
        return _status_member(status)
    if parse_long_text_marker(text) is not None:
        return WriteContentCaptureStatus.OVER_THRESHOLD
    # Claims captured but the text is missing or malformed: an unrecognized
    # record, not a stated capture-status reason.
    return None


def _whole_file_text(arguments: object) -> _WholeFileCapture:
    """Return a representable `(old_text, new_text)`, or why one isn't.

    `diff` is `None` when `arguments` does not carry a representable
    whole-file capture at all: no `before_status`/`after_status` keys, a
    binary/non-UTF-8/over-threshold write, or a deletion (no after-content).
    The caller projects every such result as `CHANGE_NO_DIFF` -- a known
    write with no representable content, never a fabricated or
    lossily-decoded string.
    """

    if not isinstance(arguments, dict):
        return _WholeFileCapture(diff=None, no_diff_reason=None)
    after_status = arguments.get("after_status")
    after_text = arguments.get("after_text")
    if after_status != _CAPTURED or not isinstance(after_text, str):
        return _WholeFileCapture(
            diff=None, no_diff_reason=_why_no_text(after_status, after_text)
        )
    before_status = arguments.get("before_status")
    before_text = arguments.get("before_text")
    if before_status == _ABSENT:
        return _WholeFileCapture(diff=(None, after_text), no_diff_reason=None)
    if before_status == _CAPTURED and isinstance(before_text, str):
        return _WholeFileCapture(diff=(before_text, after_text), no_diff_reason=None)
    # Before-content over threshold, undecodable, not a regular file, or the
    # key is simply absent (a record this module does not recognize). Never
    # represented as `old_text: None` standing in for "unknown" -- that
    # spelling is reserved for a genuine `ABSENT`, handled above.
    return _WholeFileCapture(
        diff=None, no_diff_reason=_why_no_text(before_status, before_text)
    )


def captured_file_changes(
    operations: Iterable[OperationRecord],
) -> tuple[CapturedFileChange, ...]:
    """Project the recorded file writes of one CodeRun into its change facts.

    One recorded write is one change, never merged across several touches of
    one path. A write by a subprocess or a C extension is not represented
    (see the module docstring).
    """

    changes: list[CapturedFileChange] = []
    for operation, path, direction in recorded_file_operations(operations):
        if direction is not FileOperationDirection.WRITE:
            continue
        capture = _whole_file_text(operation.request.arguments)
        if capture.diff is None:
            changes.append(
                CapturedFileChange(
                    path=path,
                    kind=CapturedFileChangeKind.CHANGE_NO_DIFF,
                    diff=None,
                    no_diff_reason=capture.no_diff_reason,
                    operation_ids=(operation.operation_id,),
                )
            )
            continue
        old_text, new_text = capture.diff
        changes.append(
            CapturedFileChange(
                path=path,
                kind=CapturedFileChangeKind.DIFF,
                diff=WholeFileDiff(path=path, new_text=new_text, old_text=old_text),
                operation_ids=(operation.operation_id,),
            )
        )
    return tuple(changes)


__all__ = ["captured_file_changes"]
