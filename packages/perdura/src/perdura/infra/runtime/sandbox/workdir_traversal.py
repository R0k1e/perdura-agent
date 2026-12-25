"""One `scandir` pass over a workspace, and the delta between two of them.

The pass reads `(size, mtime_ns)` through `os.scandir` plus
`DirEntry.stat(follow_symlinks=False)`. Neither name is replaced by the
interception layer, so this walk observes the filesystem without re-entering
Python write capture and without opening any file.

A symlink is recorded by its own `lstat` metadata and never followed, so a
symlink loop cannot make the walk diverge and a link into a skipped or
protected tree cannot smuggle that tree into the listing.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from perdura.kernel.execution.workspace_changes import (
    WORKDIR_TRAVERSAL_ENTRY_CEILING,
    WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES,
    WorkdirChange,
    WorkdirChangeKind,
    WorkdirSnapshotDelta,
)


@dataclass(frozen=True)
class WorkdirSnapshot:
    """One traversal's result: files keyed to `(size, mtime_ns)` and directories."""

    files: dict[str, tuple[int, int]] = field(default_factory=dict)
    directories: frozenset[str] = frozenset()
    truncated: bool = False


def walk_workdir(root: str) -> WorkdirSnapshot:
    """Traverse `root` once, bounded, skipping the declared directory names."""

    if not root:
        return WorkdirSnapshot()
    resolved_root = os.path.realpath(root)
    if not os.path.isdir(resolved_root):
        return WorkdirSnapshot()
    files: dict[str, tuple[int, int]] = {}
    directories: set[str] = set()
    pending: list[tuple[str, str]] = [(resolved_root, "")]
    visited = 0
    truncated = False
    while pending and not truncated:
        absolute, relative = pending.pop()
        try:
            entries = sorted(os.scandir(absolute), key=lambda item: item.name)
        except OSError:
            continue
        for entry in entries:
            if visited >= WORKDIR_TRAVERSAL_ENTRY_CEILING:
                truncated = True
                break
            visited += 1
            entry_relative = f"{relative}/{entry.name}" if relative else entry.name
            try:
                status = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES:
                    continue
                directories.add(entry_relative)
                pending.append((os.path.join(absolute, entry.name), entry_relative))
                continue
            files[entry_relative] = (status.st_size, status.st_mtime_ns)
    return WorkdirSnapshot(
        files=files,
        directories=frozenset(directories),
        truncated=truncated,
    )


def workdir_snapshot_delta(
    *,
    root: str,
    previous: WorkdirSnapshot | None,
    current: WorkdirSnapshot,
) -> WorkdirSnapshotDelta:
    """State what changed between two passes, or that there is nothing to compare."""

    resolved_root = os.path.realpath(root) if root else ""
    if previous is None:
        return WorkdirSnapshotDelta(
            root=resolved_root,
            available=False,
            truncated=current.truncated,
        )
    truncated = current.truncated or previous.truncated
    changes: list[WorkdirChange] = []
    if truncated:
        # Either walk stopped at the entry ceiling, so the two passes cover
        # different subsets of the tree. Comparing by set difference would
        # invent additions and removals; report only paths both passes observed
        # with changed metadata.
        for path, current_metadata in current.files.items():
            before = previous.files.get(path)
            if before is not None and before != current_metadata:
                changes.append(
                    WorkdirChange(
                        relative_path=path,
                        kind=WorkdirChangeKind.FILE_MODIFIED,
                        size_bytes=current_metadata[0],
                    )
                )
    else:
        for path, current_metadata in current.files.items():
            before = previous.files.get(path)
            if before is None:
                changes.append(
                    WorkdirChange(
                        relative_path=path,
                        kind=WorkdirChangeKind.FILE_ADDED,
                        size_bytes=current_metadata[0],
                    )
                )
                continue
            if before != current_metadata:
                changes.append(
                    WorkdirChange(
                        relative_path=path,
                        kind=WorkdirChangeKind.FILE_MODIFIED,
                        size_bytes=current_metadata[0],
                    )
                )
        for path in previous.files:
            if path not in current.files:
                changes.append(
                    WorkdirChange(
                        relative_path=path,
                        kind=WorkdirChangeKind.FILE_REMOVED,
                    )
                )
        for path in current.directories - previous.directories:
            changes.append(
                WorkdirChange(
                    relative_path=path,
                    kind=WorkdirChangeKind.DIRECTORY_ADDED,
                )
            )
        for path in previous.directories - current.directories:
            changes.append(
                WorkdirChange(
                    relative_path=path,
                    kind=WorkdirChangeKind.DIRECTORY_REMOVED,
                )
            )
    return WorkdirSnapshotDelta(
        root=resolved_root,
        available=True,
        truncated=truncated,
        changes=tuple(
            sorted(
                changes,
                key=lambda change: (change.relative_path, change.kind.value),
            )
        ),
    )


__all__ = [
    "WorkdirSnapshot",
    "walk_workdir",
    "workdir_snapshot_delta",
]
