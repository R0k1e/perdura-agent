"""Bounded write receipt assembly and Agent-visible rendering for a CodeRun.

Merges Python-captured writes and one workdir `scandir` delta into the single
bounded `WriteReceiptProjection` stored on `CodeRunSettlement`. The four-pass
budget guarantees that exact counts are never displaced by file lists or
content samples, even when a CodeRun touches tens of thousands of files.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import PurePosixPath

from perdura.abi.execution.file_write_capture import (
    CapturedFileChange,
    CapturedFileChangeKind,
    CapturedFileWrite,
    WholeFileDiff,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.workdir_snapshot import (
    WorkdirChange,
    WorkdirChangeKind,
    WorkdirSnapshotDelta,
    workdir_relative_path,
)
from perdura.abi.json import JsonObject, JsonValue
from perdura.kernel.execution.step_write_receipt import (
    WriteReceiptContent,
    WriteReceiptCounts,
    WriteReceiptDirectoryCount,
    WriteReceiptDirectoryListing,
    WriteReceiptEntry,
    WriteReceiptEntryKind,
    WriteReceiptKindCounts,
    WriteReceiptObservationSource,
    WriteReceiptProjection,
    WriteReceiptSample,
)
from perdura.primitive.identities import OperationId
from perdura.primitive.text import MAILBOX_ITEM_TEXT_CHAR_LIMIT, clip_cell
from pydantic import BaseModel, ConfigDict

RECEIPT_RENDERED_CHARACTER_CAP = MAILBOX_ITEM_TEXT_CHAR_LIMIT
SAMPLED_FILE_LIMIT = 5
SAMPLE_HEAD_LINES = 8
SAMPLE_MIDDLE_LINES = 8
SAMPLE_TAIL_LINES = 6
SAMPLE_LINE_CHARACTER_LIMIT = 120
DIRECTORY_LISTING_ENTRY_LIMIT = 8
DIRECTORY_LISTING_LIMIT = 8
DIRECTORY_COUNT_LIMIT = 8
PATH_BYTE_LIMIT = 160

_CAPTURED = WriteContentCaptureStatus.CAPTURED
_NO_DIFF_STATUSES = frozenset(
    {
        WriteContentCaptureStatus.OVER_THRESHOLD,
        WriteContentCaptureStatus.NOT_UTF8,
        WriteContentCaptureStatus.NOT_A_REGULAR_FILE,
    }
)

_CAPTURED_KINDS = {
    WriteContentCaptureStatus.CAPTURED: WriteReceiptEntryKind.TEXT,
    WriteContentCaptureStatus.ABSENT: WriteReceiptEntryKind.REMOVED,
    WriteContentCaptureStatus.NOT_UTF8: WriteReceiptEntryKind.BINARY,
    WriteContentCaptureStatus.NOT_A_REGULAR_FILE: WriteReceiptEntryKind.DIRECTORY,
    WriteContentCaptureStatus.OVER_THRESHOLD: WriteReceiptEntryKind.UNCAPTURED,
}

_TRAVERSED_KINDS = {
    WorkdirChangeKind.FILE_ADDED: WriteReceiptEntryKind.UNCAPTURED,
    WorkdirChangeKind.FILE_MODIFIED: WriteReceiptEntryKind.UNCAPTURED,
    WorkdirChangeKind.FILE_REMOVED: WriteReceiptEntryKind.REMOVED,
    WorkdirChangeKind.DIRECTORY_ADDED: WriteReceiptEntryKind.DIRECTORY,
    WorkdirChangeKind.DIRECTORY_REMOVED: WriteReceiptEntryKind.REMOVED,
}


class _ChangedPath(BaseModel):
    """One path's merged fact, before the character budget is spent."""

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


def _path_fits(path: str) -> bool:
    return len(path.encode("utf-8")) <= PATH_BYTE_LIMIT


def _clip_line(line: str) -> str:
    return clip_cell(line, SAMPLE_LINE_CHARACTER_LIMIT)


def _sample(text: str) -> WriteReceiptSample:
    """Bounded head, middle and tail sample of a created or oversized text file."""

    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return WriteReceiptSample(lines_total=0)
    if total <= SAMPLE_HEAD_LINES + SAMPLE_MIDDLE_LINES + SAMPLE_TAIL_LINES:
        return WriteReceiptSample(
            head=tuple(_clip_line(line) for line in lines),
            lines_total=total,
        )
    head = tuple(_clip_line(line) for line in lines[:SAMPLE_HEAD_LINES])
    tail = tuple(_clip_line(line) for line in lines[-SAMPLE_TAIL_LINES:])
    mid_start = max(
        SAMPLE_HEAD_LINES,
        (total - SAMPLE_MIDDLE_LINES) // 2,
    )
    mid_end = min(total - SAMPLE_TAIL_LINES, mid_start + SAMPLE_MIDDLE_LINES)
    middle = tuple(_clip_line(line) for line in lines[mid_start:mid_end])
    return WriteReceiptSample(
        head=head,
        middle=middle,
        tail=tail,
        lines_total=total,
    )


def build_code_run_write_receipt(
    captures: Sequence[CapturedFileWrite],
    delta: WorkdirSnapshotDelta | None,
) -> WriteReceiptProjection | None:
    """Join captured Python writes and a workdir delta into one bounded receipt.

    Returns `None` when nothing in the workspace changed (including when a
    CodeRun only rewrote a file with identical bytes).
    """

    effective_delta = delta if delta is not None else WorkdirSnapshotDelta()
    changes = _merged_changes(captures, effective_delta)
    if not changes and not effective_delta.truncated:
        return None
    return _assemble(
        changes,
        traversal_truncated=effective_delta.truncated,
        traversal_unavailable=not effective_delta.available,
    )


def _merged_changes(
    captures: Sequence[CapturedFileWrite],
    delta: WorkdirSnapshotDelta,
) -> tuple[_ChangedPath, ...]:
    root = delta.root
    by_path: dict[str, list[CapturedFileWrite]] = defaultdict(list)
    for capture in captures:
        relative = workdir_relative_path(root, capture.path)
        if relative is None:
            continue
        by_path[relative].append(capture)
    traversal_sizes = {
        change.relative_path: change.size_bytes for change in delta.changes
    }
    merged: dict[str, _ChangedPath] = {}
    unchanged: set[str] = set()
    for path, entries in by_path.items():
        if _leaves_content_unchanged(first=entries[0], last=entries[-1]):
            unchanged.add(path)
            continue
        merged[path] = _captured_change(
            path,
            first=entries[0],
            last=entries[-1],
            traversal_size=traversal_sizes.get(path),
        )
    for change in delta.changes:
        if change.relative_path in merged or change.relative_path in unchanged:
            continue
        merged[change.relative_path] = _traversed_change(change)
    return tuple(
        sorted(
            merged.values(),
            key=lambda entry: (-(entry.size_bytes or 0), entry.path),
        )
    )


def _leaves_content_unchanged(
    *, first: CapturedFileWrite, last: CapturedFileWrite
) -> bool:
    if first.before_sha256 is not None and last.after_sha256 is not None:
        return first.before_sha256 == last.after_sha256
    return (
        first.before_status is _CAPTURED
        and last.after_status is _CAPTURED
        and first.before_text is not None
        and first.before_text == last.after_text
    )


def _captured_change(
    path: str,
    *,
    first: CapturedFileWrite,
    last: CapturedFileWrite,
    traversal_size: int | None,
) -> _ChangedPath:
    after_status = last.after_status
    after_text = last.after_text if after_status is _CAPTURED else None
    before_text = first.before_text if first.before_status is _CAPTURED else None
    kind = (
        WriteReceiptEntryKind.UNCAPTURED
        if after_status is None
        else _CAPTURED_KINDS[after_status]
    )
    no_diff_reason = _no_diff_reason(first.before_status, after_status)
    size_bytes = (
        len(after_text.encode("utf-8")) if after_text is not None else traversal_size
    )
    return _ChangedPath(
        path=path,
        kind=kind,
        size_bytes=size_bytes,
        observed_by=WriteReceiptObservationSource.CAPTURE,
        no_diff_reason=no_diff_reason,
        before_text=before_text if after_text is not None else None,
        after_text=after_text,
        operation_ids=(last.operation_id,),
    )


def _no_diff_reason(
    before_status: WriteContentCaptureStatus,
    after_status: WriteContentCaptureStatus | None,
) -> WriteContentCaptureStatus | None:
    if after_status in _NO_DIFF_STATUSES:
        return after_status
    if before_status in _NO_DIFF_STATUSES:
        return before_status
    return None


def _traversed_change(change: WorkdirChange) -> _ChangedPath:
    return _ChangedPath(
        path=change.relative_path,
        kind=_TRAVERSED_KINDS[change.kind],
        size_bytes=change.size_bytes,
        observed_by=WriteReceiptObservationSource.TRAVERSAL,
    )


def _assemble(
    changes: tuple[_ChangedPath, ...],
    *,
    traversal_truncated: bool,
    traversal_unavailable: bool,
) -> WriteReceiptProjection:
    counts = _counts(changes)
    listings = _listings(changes)
    candidates = _content_candidates(changes)
    envelope = _rendered_size(
        {
            "counts": _agent_visible_counts(counts),
            "changed": [],
            "paths_not_listed": len(changes),
            "directories": [],
            "listings_not_listed": len(listings),
            "content": [],
            "samples_not_listed": len(changes),
            "truncated": True,
            "note": "workspace is too large to compare fully",
            "traversal_unavailable": True,
        }
    )
    budget = max(RECEIPT_RENDERED_CHARACTER_CAP - envelope, 0)
    spent = 0
    capped = False

    fitting = tuple(change for change in changes if _path_fits(change.path))
    oversized = len(changes) - len(fitting)
    if oversized:
        capped = True

    listed: list[WriteReceiptEntry] = []
    for change in fitting:
        entry = change.entry()
        cost = _element_cost(agent_visible_entry(entry))
        if spent + cost > budget:
            capped = True
            break
        listed.append(entry)
        spent += cost

    shown: list[WriteReceiptDirectoryListing] = []
    if not capped:
        for listing in listings:
            cost = _element_cost(agent_visible_directory_listing(listing))
            if spent + cost > budget:
                capped = True
                break
            shown.append(listing)
            spent += cost

    carried: list[WriteReceiptContent] = []
    if not capped:
        for candidate in candidates:
            remaining = budget - spent
            if remaining <= 0:
                capped = True
                break
            oversized_diff = candidate.before_text is not None and (
                len(candidate.before_text) + len(candidate.after_text or "") > remaining
            )
            content = None if oversized_diff else candidate.content()
            if oversized_diff or (
                content is not None
                and _element_cost(agent_visible_content(content)) > remaining
            ):
                capped = True
                content = (
                    WriteReceiptContent(
                        path=candidate.path, sample=_sample(candidate.after_text)
                    )
                    if candidate.after_text is not None
                    else None
                )
            if content is None:
                continue
            cost = _element_cost(agent_visible_content(content))
            if cost > remaining:
                capped = True
                continue
            carried.append(content)
            spent += cost

    return WriteReceiptProjection(
        counts=counts,
        changed=tuple(listed),
        paths_not_listed=oversized + (len(fitting) - len(listed)),
        directories=tuple(shown),
        listings_not_listed=len(listings) - len(shown),
        content=tuple(carried),
        samples_not_listed=len(changes) - len(carried),
        truncated=capped or traversal_truncated,
        traversal_unavailable=traversal_unavailable,
    )


def _counts(changes: tuple[_ChangedPath, ...]) -> WriteReceiptCounts:
    kinds = Counter(change.kind for change in changes)
    directories = Counter(_parent_directory(change.path) for change in changes)
    ranked = sorted(directories.items(), key=lambda item: (-item[1], item[0]))
    return WriteReceiptCounts(
        changed_total=len(changes),
        by_kind=WriteReceiptKindCounts(
            text=kinds[WriteReceiptEntryKind.TEXT],
            binary=kinds[WriteReceiptEntryKind.BINARY],
            removed=kinds[WriteReceiptEntryKind.REMOVED],
            directory=kinds[WriteReceiptEntryKind.DIRECTORY],
            uncaptured=kinds[WriteReceiptEntryKind.UNCAPTURED],
        ),
        by_directory=tuple(
            WriteReceiptDirectoryCount(directory=directory, changed=changed)
            for directory, changed in ranked[:DIRECTORY_COUNT_LIMIT]
        ),
        directories_total=len(ranked),
        directories_not_counted=max(len(ranked) - DIRECTORY_COUNT_LIMIT, 0),
    )


def _listings(
    changes: tuple[_ChangedPath, ...],
) -> tuple[WriteReceiptDirectoryListing, ...]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for change in changes:
        grouped[_parent_directory(change.path)].append(PurePosixPath(change.path).name)
    ranked = sorted(
        ((directory, names) for directory, names in grouped.items() if len(names) > 1),
        key=lambda item: (-len(item[1]), item[0]),
    )
    return tuple(
        WriteReceiptDirectoryListing(
            directory=directory,
            entries=tuple(sorted(names)[:DIRECTORY_LISTING_ENTRY_LIMIT]),
            entries_total=len(names),
        )
        for directory, names in ranked[:DIRECTORY_LISTING_LIMIT]
    )


def _content_candidates(
    changes: tuple[_ChangedPath, ...],
) -> tuple[_ChangedPath, ...]:
    readable = tuple(change for change in changes if change.after_text is not None)
    return readable[:SAMPLED_FILE_LIMIT]


def _parent_directory(path: str) -> str:
    parent = str(PurePosixPath(path).parent)
    return parent if parent not in {"", "."} else "."


def _element_cost(element: JsonValue) -> int:
    return _rendered_size(element) + len(", ")


def _rendered_size(element: JsonValue) -> int:
    return len(json.dumps(element, ensure_ascii=False))


def agent_visible_receipt(receipt: WriteReceiptProjection) -> JsonObject:
    """The receipt the Agent reads: no internal id, no zero count, no false flag."""

    visible: JsonObject = {"counts": _agent_visible_counts(receipt.counts)}
    if receipt.changed:
        visible["changed"] = [agent_visible_entry(entry) for entry in receipt.changed]
    if receipt.paths_not_listed:
        visible["paths_not_listed"] = receipt.paths_not_listed
    if receipt.directories:
        visible["directories"] = [
            agent_visible_directory_listing(listing) for listing in receipt.directories
        ]
    if receipt.listings_not_listed:
        visible["listings_not_listed"] = receipt.listings_not_listed
    if receipt.content:
        visible["content"] = [
            agent_visible_content(content) for content in receipt.content
        ]
    if receipt.samples_not_listed:
        visible["samples_not_listed"] = receipt.samples_not_listed
    if receipt.truncated:
        visible["truncated"] = True
        visible["note"] = "workspace is too large to compare fully"
    if receipt.traversal_unavailable:
        visible["traversal_unavailable"] = True
    return visible


def _agent_visible_counts(counts: WriteReceiptCounts) -> JsonObject:
    visible: JsonObject = {
        "changed_total": counts.changed_total,
        "by_kind": {
            name: value
            for name, value in (
                ("text", counts.by_kind.text),
                ("binary", counts.by_kind.binary),
                ("removed", counts.by_kind.removed),
                ("directory", counts.by_kind.directory),
                ("uncaptured", counts.by_kind.uncaptured),
            )
            if value
        },
    }
    if counts.by_directory:
        visible["by_directory"] = [
            {"directory": row.directory, "changed": row.changed}
            for row in counts.by_directory
        ]
    if counts.directories_total:
        visible["directories_total"] = counts.directories_total
    if counts.directories_not_counted:
        visible["directories_not_counted"] = counts.directories_not_counted
    return visible


def agent_visible_entry(entry: WriteReceiptEntry) -> JsonObject:
    visible: JsonObject = {"path": entry.path, "kind": entry.kind.value}
    if entry.size_bytes is not None:
        visible["size_bytes"] = entry.size_bytes
    if entry.no_diff_reason is not None:
        visible["no_diff_reason"] = entry.no_diff_reason.value
    return visible


def agent_visible_directory_listing(
    listing: WriteReceiptDirectoryListing,
) -> JsonObject:
    visible: JsonObject = {"directory": listing.directory}
    if listing.entries:
        visible["entries"] = list(listing.entries)
    if listing.entries_total:
        visible["entries_total"] = listing.entries_total
    return visible


def _agent_visible_change(change: CapturedFileChange) -> JsonObject:
    visible: JsonObject = {"path": change.path, "kind": change.kind.value}
    if change.diff is not None:
        visible["diff"] = {
            "path": change.diff.path,
            "new_text": change.diff.new_text,
            "old_text": change.diff.old_text,
        }
    if change.no_diff_reason is not None:
        visible["no_diff_reason"] = change.no_diff_reason.value
    return visible


def agent_visible_content(content: WriteReceiptContent) -> JsonObject:
    visible: JsonObject = {"path": content.path}
    if content.sample is not None:
        sample: JsonObject = {"lines_total": content.sample.lines_total}
        if content.sample.head:
            sample["head"] = list(content.sample.head)
        if content.sample.middle:
            sample["middle"] = list(content.sample.middle)
        if content.sample.tail:
            sample["tail"] = list(content.sample.tail)
        visible["sample"] = sample
    if content.change is not None:
        visible["change"] = _agent_visible_change(content.change)
    return visible


__all__ = [
    "DIRECTORY_COUNT_LIMIT",
    "DIRECTORY_LISTING_ENTRY_LIMIT",
    "DIRECTORY_LISTING_LIMIT",
    "PATH_BYTE_LIMIT",
    "RECEIPT_RENDERED_CHARACTER_CAP",
    "SAMPLED_FILE_LIMIT",
    "SAMPLE_HEAD_LINES",
    "SAMPLE_LINE_CHARACTER_LIMIT",
    "SAMPLE_MIDDLE_LINES",
    "SAMPLE_TAIL_LINES",
    "agent_visible_content",
    "agent_visible_directory_listing",
    "agent_visible_entry",
    "agent_visible_receipt",
    "build_code_run_write_receipt",
]
