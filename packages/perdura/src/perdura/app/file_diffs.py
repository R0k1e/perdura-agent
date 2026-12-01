"""A whole-file Diff read-only projection of one Step's captured writes.

The projection states a complete file before and after a modification as two
whole-file strings, never a hunk or fragment.
`CapturedFileChange.no_diff_reason` (the reason a `CHANGE_NO_DIFF` entry
carries no Diff) is the one field mapping on top of this projection.

This module never talks JSON-RPC and defines no wire route -- it is the
read-side projection of captured writes.

`WholeFileDiff`, `CapturedFileChange`, and `CapturedFileChangeKind` live in
`perdura.abi.execution.file_write_capture` (the-guide-layer-teaches-the-contract,
WRITE-DIFF-001/002): the Kernel's own captured-write mailbox projection needs
the same shapes and `perdura.kernel` may not import `perdura.app` (the architecture
DAG `lint-imports` enforces). Re-exported here so this module's own callers --
the Dashboard history query and the CLI run report -- share one import path.

The join is the Operation authority's own, reused verbatim:
`step_recorded_file_operations` is the one Step-to-Operation path-extraction authority;
this module performs no separate traversal and no separate path-extraction rule. Every
field is read from a record already committed at write time (the W3c capture) -- no
stat, directory walk, content read, or existence inference happens here.

Known, deliberate boundary: this projection covers modifications made
through the Task's own Python execution -- exactly what the W3c interception
layer (`perdura.infra.runtime.sandbox.patches`) captures. A write made by a
subprocess or by a C extension is never observed by that layer and is
therefore never observed here either; there is no backstop scan and no
"changed, provenance unknown" class. A consumer of this projection sees only
what Perdura's Python-level capture actually saw, stated plainly rather than
implying broader coverage than the implementation has.
"""

from __future__ import annotations

from typing import NamedTuple

from perdura.abi.execution.file_write_capture import (
    CapturedFileChange,
    CapturedFileChangeKind,
    WholeFileDiff,
    WriteContentCaptureStatus,
)
from perdura.kernel.operation.file_paths import (
    OperationHistory,
    step_recorded_file_operations,
)
from perdura.kernel.vfs.policy.access_policy import FileOperationDirection
from perdura.primitive.identities import StepId
from pydantic import BaseModel, ConfigDict

_CAPTURED = WriteContentCaptureStatus.CAPTURED.value
_ABSENT = WriteContentCaptureStatus.ABSENT.value


class StepFileChanges(BaseModel):
    """One Step's complete captured-write change-fact projection.

    Covers only writes the W3c interception layer captured. A write made by
    a subprocess or a C extension is not observed by that layer and is not
    represented here -- a known, deliberate boundary, not an omission to
    paper over.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: StepId
    changes: tuple[CapturedFileChange, ...]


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
        if after_status == _CAPTURED:
            # Claims captured but the text is missing or malformed: an
            # unrecognized record, not a stated capture-status reason.
            return _WholeFileCapture(diff=None, no_diff_reason=None)
        return _WholeFileCapture(diff=None, no_diff_reason=_status_member(after_status))
    before_status = arguments.get("before_status")
    before_text = arguments.get("before_text")
    if before_status == _ABSENT:
        return _WholeFileCapture(diff=(None, after_text), no_diff_reason=None)
    if before_status == _CAPTURED and isinstance(before_text, str):
        return _WholeFileCapture(diff=(before_text, after_text), no_diff_reason=None)
    if before_status == _CAPTURED:
        # Claims captured but the text is missing or malformed: an
        # unrecognized record, not a stated capture-status reason.
        return _WholeFileCapture(diff=None, no_diff_reason=None)
    # Before-content over threshold, undecodable, not a regular file, or the
    # key is simply absent (a record this module does not recognize). Never
    # represented as `old_text: None` standing in for "unknown" -- that
    # spelling is reserved for a genuine `ABSENT`, handled above.
    return _WholeFileCapture(diff=None, no_diff_reason=_status_member(before_status))


def step_file_changes(
    state: OperationHistory,
    step_id: StepId,
) -> StepFileChanges:
    """Project one Step's recorded file writes into captured-write change facts.

    Reuses `step_recorded_file_operations` -- the one Step-to-Operation join
    -- for every WRITE-direction record (Required
    enforcement: only WRITE-classified records are eligible for a Diff).
    Each is classified individually, one Operation record per
    `CapturedFileChange` (the projection reads "one captured
    write-operation record" at a time, never merged across a Step's multiple
    touches of one path).

    Covers exactly what the Task's own Python execution captured through the
    W3c interception layer; a subprocess or C-extension write is not
    represented (see module docstring).
    """

    changes: list[CapturedFileChange] = []
    for operation, path, direction in step_recorded_file_operations(state, step_id):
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

    return StepFileChanges(step_id=step_id, changes=tuple(changes))


__all__ = [
    "CapturedFileChange",
    "CapturedFileChangeKind",
    "StepFileChanges",
    "WholeFileDiff",
    "step_file_changes",
]
