"""One `scandir` pass over a Task workdir, and the delta between two of them.

The pass reads `(size, mtime_ns)` through `os.scandir` plus
`DirEntry.stat(follow_symlinks=False)`. Neither name is one the interception
layer replaces: `install_patches` rebinds `os.stat`
(`perdura.infra.runtime.sandbox.patches`) and installs nothing over
`os.scandir`, and `DirEntry.stat()` is a method on the entry object rather
than a call through the `os.stat` name. So this walk observes the filesystem
without re-entering the layer it complements, and without ledgering itself as
an Agent write.

A symlink is recorded by its own `lstat` metadata and never followed, so a
symlink loop cannot make the walk diverge and a link into a skipped tree
cannot smuggle that tree back in.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from perdura.abi.execution.workdir_snapshot import (
    WORKDIR_TRAVERSAL_ENTRY_CEILING,
    WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES,
    WorkdirChange,
    WorkdirChangeKind,
    WorkdirSnapshotDelta,
)


@dataclass(frozen=True)
class WorkdirSnapshot:
    """One traversal's whole result: what exists, and how big and how recent.

    Files are keyed by workdir-relative path to `(size, mtime_ns)`;
    directories are held as bare existence, because a directory's own mtime
    moves whenever a child is added or removed and comparing it would report
    every parent of every written file as changed.

    A plain dataclass rather than a validated model: it never crosses a
    process boundary -- the sandbox residency holds it and only ever hands
    out the `WorkdirSnapshotDelta` computed from it -- and validating twenty
    thousand entries per Step would buy nothing at that cost.
    """

    files: dict[str, tuple[int, int]] = field(default_factory=dict)
    directories: frozenset[str] = frozenset()
    truncated: bool = False


def walk_workdir(root: str) -> WorkdirSnapshot:
    """Traverse `root` once, bounded, skipping the declared directory names."""

    if not root or not os.path.isdir(root):
        return WorkdirSnapshot()
    files: dict[str, tuple[int, int]] = {}
    directories: set[str] = set()
    pending: list[tuple[str, str]] = [(root, "")]
    visited = 0
    truncated = False
    while pending and not truncated:
        absolute, relative = pending.pop()
        try:
            entries = list(os.scandir(absolute))
        except OSError:
            # A directory that vanished or refused a read mid-walk is one this
            # pass cannot describe. Reporting the rest is the accurate answer;
            # inventing an entry for it would not be.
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
    """State what changed between two passes, or that there is nothing to compare.

    `previous is None` is the first Step of a residency. It reports
    `available=False` and no changes, rather than reporting every path in the
    workdir as newly written -- a workdir seeded before the Task ran is not
    the Step's own effect.
    """

    if previous is None:
        return WorkdirSnapshotDelta(
            root=root,
            available=False,
            truncated=current.truncated,
        )
    changes: list[WorkdirChange] = []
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
        root=root,
        available=True,
        truncated=current.truncated or previous.truncated,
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
