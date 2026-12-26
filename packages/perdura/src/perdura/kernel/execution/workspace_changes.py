"""Compact workspace change summaries for settled CodeRuns.

Python file writes are observed by the interception layer; writes from shell
subprocesses or C extensions are observed by comparing a start-of-CodeRun and
end-of-CodeRun ``os.scandir`` traversal. Both join into one frozen
``WorkspaceChanges`` record containing exact counts plus bounded names with
kind and byte size, rendered into at most ``WORKSPACE_CHANGES_CHAR_CAP``
characters with no file bodies or diffs.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from enum import StrEnum, unique
from pathlib import PurePosixPath

from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_RMDIR,
    FILE_WRITE_OP_RMTREE,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.workdir import PERDURA_ROOT_RELATIVE
from pydantic import BaseModel, ConfigDict, Field

WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        PERDURA_ROOT_RELATIVE,
    }
)

WORKDIR_TRAVERSAL_ENTRY_CEILING = 20_000
WORKSPACE_CHANGES_CHAR_CAP = 1_000
_INCOMPLETE_NOTE = "workspace could not be compared fully"
_CAPTURED = WriteContentCaptureStatus.CAPTURED
_ABSENT = WriteContentCaptureStatus.ABSENT


@unique
class WorkdirChangeKind(StrEnum):
    """What one path's ``(size, mtime_ns)`` comparison says happened to it."""

    FILE_ADDED = "file_added"
    FILE_MODIFIED = "file_modified"
    FILE_REMOVED = "file_removed"
    DIRECTORY_ADDED = "directory_added"
    DIRECTORY_REMOVED = "directory_removed"


class WorkdirChange(BaseModel):
    """One workdir path the traversal saw appear, change size or mtime, or go."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    relative_path: str = Field(min_length=1)
    kind: WorkdirChangeKind
    size_bytes: int | None = None


class WorkdirSnapshotDelta(BaseModel):
    """What one CodeRun's start/end traversal saw; `truncated` when not all of it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: str = ""
    available: bool = False
    truncated: bool = False
    changes: tuple[WorkdirChange, ...] = ()


def workdir_relative_path(root: str, absolute_path: str) -> str | None:
    """State an absolute path relative to ``root``, or ``None`` if outside/skipped."""

    if not root:
        return None
    candidate = PurePosixPath(absolute_path)
    if not candidate.is_relative_to(PurePosixPath(root)):
        return None
    relative = candidate.relative_to(PurePosixPath(root))
    if str(relative) == ".":
        return None
    if WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES.intersection(relative.parts):
        return None
    return str(relative)


@unique
class WorkspaceChangeKind(StrEnum):
    """Agent-facing change kind for one path in a settled CodeRun."""

    ADDED = "added"
    CHANGED = "changed"
    REMOVED = "removed"
    DIRECTORY = "directory"


class WorkspaceChange(BaseModel):
    """One changed workspace path with its kind and optional byte size."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    kind: WorkspaceChangeKind
    size_bytes: int | None = Field(default=None, ge=0)


class WorkspaceChanges(BaseModel):
    """Bounded summary of workspace paths changed while a CodeRun ran."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    added: int = Field(default=0, ge=0)
    changed: int = Field(default=0, ge=0)
    removed: int = Field(default=0, ge=0)
    directories: int = Field(default=0, ge=0)
    entries: tuple[WorkspaceChange, ...] = ()
    omitted: int = Field(default=0, ge=0)
    incomplete: bool = False


def build_workspace_changes(
    captures: Sequence[CapturedFileWrite],
    delta: WorkdirSnapshotDelta | None,
) -> WorkspaceChanges | None:
    """Join captured Python writes and a workdir delta into one bounded summary."""

    effective = delta if delta is not None else WorkdirSnapshotDelta()
    incomplete = effective.truncated or not effective.available
    merged = _merge_changes(captures, effective)
    if not merged and not effective.truncated:
        return None
    counts = Counter(item.kind for item in merged)
    added = counts[WorkspaceChangeKind.ADDED]
    changed = counts[WorkspaceChangeKind.CHANGED]
    removed = counts[WorkspaceChangeKind.REMOVED]
    directories = counts[WorkspaceChangeKind.DIRECTORY]
    total = len(merged)

    kept: list[WorkspaceChange] = []
    for item in merged:
        candidate = WorkspaceChanges(
            added=added,
            changed=changed,
            removed=removed,
            directories=directories,
            entries=(*kept, item),
            omitted=total - len(kept) - 1,
            incomplete=incomplete,
        )
        if len(render_workspace_changes(candidate)) > WORKSPACE_CHANGES_CHAR_CAP:
            break
        kept.append(item)

    return WorkspaceChanges(
        added=added,
        changed=changed,
        removed=removed,
        directories=directories,
        entries=tuple(kept),
        omitted=total - len(kept),
        incomplete=incomplete,
    )


def render_workspace_changes(changes: WorkspaceChanges) -> str:
    """Render ``changes`` as one compact line within ``WORKSPACE_CHANGES_CHAR_CAP``."""

    count_parts = [
        f"{count} {label}"
        for count, label in (
            (changes.added, "added"),
            (changes.changed, "changed"),
            (changes.removed, "removed"),
            (
                changes.directories,
                "directory" if changes.directories == 1 else "directories",
            ),
        )
        if count
    ]
    item_parts = [_format_entry(entry) for entry in changes.entries]
    if changes.omitted:
        item_parts.append(f"+{changes.omitted} more")
    if count_parts and item_parts:
        summary = f"{', '.join(count_parts)} ({', '.join(item_parts)})"
    elif count_parts:
        summary = ", ".join(count_parts)
    else:
        summary = ""
    if changes.incomplete:
        return f"{summary}; {_INCOMPLETE_NOTE}" if summary else _INCOMPLETE_NOTE
    return summary


def _format_entry(entry: WorkspaceChange) -> str:
    if entry.kind is WorkspaceChangeKind.DIRECTORY:
        return f"{entry.path}/ directory"
    if entry.size_bytes is not None:
        return f"{entry.path} {entry.kind.value} {entry.size_bytes}B"
    return f"{entry.path} {entry.kind.value}"


def _merge_changes(
    captures: Sequence[CapturedFileWrite],
    delta: WorkdirSnapshotDelta,
) -> tuple[WorkspaceChange, ...]:
    by_path: dict[str, list[CapturedFileWrite]] = defaultdict(list)
    for capture in captures:
        relative = workdir_relative_path(delta.root, capture.path)
        if relative is not None:
            by_path[relative].append(capture)

    traversal_sizes = {
        change.relative_path: change.size_bytes for change in delta.changes
    }
    merged: dict[str, WorkspaceChange] = {}
    unchanged: set[str] = set()
    for path, entries in by_path.items():
        first, last = entries[0], entries[-1]
        if _leaves_content_unchanged(first=first, last=last):
            unchanged.add(path)
            continue
        merged[path] = _from_capture(
            path,
            first=first,
            last=last,
            traversal_size=traversal_sizes.get(path),
        )
    for change in delta.changes:
        if change.relative_path in merged or change.relative_path in unchanged:
            continue
        merged[change.relative_path] = _from_traversal(change)
    return tuple(merged[path] for path in sorted(merged))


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


def _from_capture(
    path: str,
    *,
    first: CapturedFileWrite,
    last: CapturedFileWrite,
    traversal_size: int | None,
) -> WorkspaceChange:
    if last.op_name in (FILE_WRITE_OP_RMDIR, FILE_WRITE_OP_RMTREE):
        return WorkspaceChange(path=path, kind=WorkspaceChangeKind.REMOVED)
    if last.after_status is _ABSENT:
        return WorkspaceChange(path=path, kind=WorkspaceChangeKind.REMOVED)
    kind = (
        WorkspaceChangeKind.ADDED
        if first.before_status is _ABSENT
        else WorkspaceChangeKind.CHANGED
    )
    size_bytes = (
        traversal_size
        if traversal_size is not None
        else len(last.after_text.encode("utf-8"))
        if last.after_text is not None
        else None
    )
    return WorkspaceChange(path=path, kind=kind, size_bytes=size_bytes)


def _from_traversal(change: WorkdirChange) -> WorkspaceChange:
    match change.kind:
        case WorkdirChangeKind.FILE_ADDED:
            kind = WorkspaceChangeKind.ADDED
        case WorkdirChangeKind.FILE_MODIFIED:
            kind = WorkspaceChangeKind.CHANGED
        case WorkdirChangeKind.FILE_REMOVED:
            kind = WorkspaceChangeKind.REMOVED
        case WorkdirChangeKind.DIRECTORY_ADDED | WorkdirChangeKind.DIRECTORY_REMOVED:
            kind = WorkspaceChangeKind.DIRECTORY
    return WorkspaceChange(
        path=change.relative_path,
        kind=kind,
        size_bytes=change.size_bytes,
    )


__all__ = [
    "WORKDIR_TRAVERSAL_ENTRY_CEILING",
    "WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES",
    "WORKSPACE_CHANGES_CHAR_CAP",
    "WorkdirChange",
    "WorkdirChangeKind",
    "WorkdirSnapshotDelta",
    "WorkspaceChange",
    "WorkspaceChangeKind",
    "WorkspaceChanges",
    "build_workspace_changes",
    "render_workspace_changes",
    "workdir_relative_path",
]
