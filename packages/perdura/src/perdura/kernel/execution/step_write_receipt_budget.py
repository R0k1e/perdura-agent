"""One path's merged fact, and the small text-bounding rules its content uses.

`step_write_receipt` declares what a receipt is: its Message name, the budget
table, and the shapes an entry may take. `step_write_receipt_assembly` spends
the byte budget across a whole change set (`RECEIPT-007`) -- merging the two
write sources, matching checkable WorkItems, and running the four-pass spend
order. This module sits between them: `_ChangedPath` is the one merged fact
per path that assembly module builds from, and `CheckableWorkItemCandidate`
is the input shape it takes for the WorkItem match. Both need the small pure
line/path-bounding helpers below, which is why those stay here rather than in
the module that spends the budget: `_ChangedPath.content()` calls `_sample`
directly, and moving it across the split would be the one-way import
pointing backwards.
"""

from __future__ import annotations

from perdura.abi.execution.file_write_capture import (
    CapturedFileChange,
    CapturedFileChangeKind,
    WholeFileDiff,
    WriteContentCaptureStatus,
)
from perdura.kernel.execution.step_write_receipt import (
    PATH_BYTE_LIMIT,
    SAMPLE_HEAD_LINES,
    SAMPLE_LINE_CHARACTER_LIMIT,
    SAMPLE_MIDDLE_LINES,
    SAMPLE_TAIL_LINES,
    WriteReceiptContent,
    WriteReceiptEntry,
    WriteReceiptEntryKind,
    WriteReceiptObservationSource,
    WriteReceiptSample,
)
from perdura.primitive.identities import OperationId
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict

_CAPTURED = WriteContentCaptureStatus.CAPTURED

# The three statuses that mean "content existed and could not be captured".
# `ABSENT` is deliberately not among them: it is a genuine fact -- no prior
# file, or no file left after the write -- and folding it in would turn "this
# file was created" into "this file's content could not be read".
_NO_DIFF_STATUSES = frozenset(
    {
        WriteContentCaptureStatus.OVER_THRESHOLD,
        WriteContentCaptureStatus.NOT_UTF8,
        WriteContentCaptureStatus.NOT_A_REGULAR_FILE,
    }
)


class _ChangedPath(BaseModel):
    """One path's merged fact, before any budget is spent on it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    kind: WriteReceiptEntryKind
    size_bytes: int | None
    observed_by: WriteReceiptObservationSource
    no_diff_reason: WriteContentCaptureStatus | None = None
    before_text: str | None = None
    after_text: str | None = None
    operation_ids: tuple[OperationId, ...] = ()

    def entry(self) -> WriteReceiptEntry:
        return WriteReceiptEntry(
            path=self.path,
            kind=self.kind,
            size_bytes=self.size_bytes,
            observed_by=self.observed_by,
            no_diff_reason=self.no_diff_reason,
        )

    def content(self) -> WriteReceiptContent | None:
        """The content form this path has, or `None` if it has none.

        A modified file with both sides captured is the existing `WholeFileDiff`
        shape, unchanged. A created file is the bounded sample. Everything
        else -- a removal, a directory, a refused capture, a path only the
        traversal saw -- has no content, and this returns `None` rather than
        anything that would read as one.
        """

        if self.after_text is None:
            return None
        if self.before_text is not None:
            return WriteReceiptContent(
                path=self.path,
                change=CapturedFileChange(
                    path=self.path,
                    kind=CapturedFileChangeKind.DIFF,
                    diff=WholeFileDiff(
                        path=self.path,
                        new_text=self.after_text,
                        old_text=self.before_text,
                    ),
                    operation_ids=self.operation_ids,
                ),
            )
        return WriteReceiptContent(path=self.path, sample=_sample(self.after_text))


class CheckableWorkItemCandidate(BaseModel):
    """One active WorkItem's goal and ``done_when`` claim text, read from live
    Work state at Step exit.

    Not part of the persisted `StepWriteReceipt`: a parameter type only, built
    by `decide_record_step_exit` from the work slice it was given (which this pure
    module never reads directly -- RECEIPT-001's read-only discipline keeps
    it to the Command and what its caller already read) and matched here,
    once, against this Step's own written text paths. Only the goals of the
    candidates that actually match travel onward, as
    `WriteReceiptCheckableWorkItem` (`step_write_receipt.py`); the claim text
    itself never reaches the receipt. ``done_when_source`` is now the claim
    prose itself --
    there is no separate declared-inputs text to scan alongside it any more.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    goal: str
    done_when_source: str


def _sample(text: str) -> WriteReceiptSample:
    lines = text.splitlines()
    budget = SAMPLE_HEAD_LINES + SAMPLE_MIDDLE_LINES + SAMPLE_TAIL_LINES
    if len(lines) <= budget:
        return WriteReceiptSample(
            head=tuple(clip_cell(line, SAMPLE_LINE_CHARACTER_LIMIT) for line in lines),
            lines_total=len(lines),
        )
    middle_start = (len(lines) - SAMPLE_MIDDLE_LINES) // 2
    return WriteReceiptSample(
        head=tuple(
            clip_cell(line, SAMPLE_LINE_CHARACTER_LIMIT)
            for line in lines[:SAMPLE_HEAD_LINES]
        ),
        middle=tuple(
            clip_cell(line, SAMPLE_LINE_CHARACTER_LIMIT)
            for line in lines[middle_start : middle_start + SAMPLE_MIDDLE_LINES]
        ),
        tail=tuple(
            clip_cell(line, SAMPLE_LINE_CHARACTER_LIMIT)
            for line in lines[-SAMPLE_TAIL_LINES:]
        ),
        lines_total=len(lines),
    )


def _path_fits(path: str) -> bool:
    return len(path.encode("utf-8")) <= PATH_BYTE_LIMIT


__all__ = ["CheckableWorkItemCandidate"]
