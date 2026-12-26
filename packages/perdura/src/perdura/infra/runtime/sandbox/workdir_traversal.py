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
from pathlib import PurePosixPath

from perdura.kernel.execution.workdir_listing import (
    WORKDIR_LISTING_DIRECTORY_LIMIT,
    WorkdirListing,
    bound_workdir_listing,
)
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
    # Files and directories that are there and could not be read.
    unread: frozenset[str] = frozenset()


def _scan_one_level(
    directory: str,
    *,
    relative_prefix: str,
) -> tuple[list[str], list[str], bool]:
    """The names in one directory, without stat(), and whether some are missing.

    A directory answers in its own order, so the first names of the alphabet
    are known only once all are read. The ceiling is far above a usual folder.
    """

    files: list[str] = []
    directories: list[str] = []
    seen = 0
    truncated = False
    try:
        with os.scandir(directory) as iterator:
            for entry in iterator:
                if seen >= WORKDIR_TRAVERSAL_ENTRY_CEILING:
                    truncated = True
                    break
                seen += 1
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    truncated = True
                    continue
                if is_dir and entry.name in WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES:
                    continue
                relative = (
                    f"{relative_prefix}/{entry.name}" if relative_prefix else entry.name
                )
                if is_dir:
                    directories.append(relative)
                else:
                    files.append(relative)
    except (FileNotFoundError, NotADirectoryError):
        return [], [], False
    except OSError:
        truncated = True
    return files, directories, truncated


def list_workdir(root: str) -> WorkdirListing:
    """Build the bounded two-level workspace listing without walking deep or huge folders."""

    if not root:
        return WorkdirListing()
    resolved_root = os.path.realpath(root)
    if not os.path.isdir(resolved_root):
        return WorkdirListing()
    top_files, top_dirs, truncated = _scan_one_level(
        resolved_root,
        relative_prefix="",
    )
    top_listing = bound_workdir_listing(
        files=top_files, directories=top_dirs, truncated=truncated
    )
    listed_dirs = [
        entry.path.removesuffix("/")
        for entry in top_listing.entries
        if entry.path.endswith("/")
    ][:WORKDIR_LISTING_DIRECTORY_LIMIT]
    all_files = list(top_files)
    all_dirs = list(top_dirs)
    for directory in listed_dirs:
        child_files, child_dirs, child_truncated = _scan_one_level(
            os.path.join(resolved_root, directory),
            relative_prefix=directory,
        )
        all_files.extend(child_files)
        all_dirs.extend(child_dirs)
        truncated = truncated or child_truncated
    return bound_workdir_listing(
        files=all_files,
        directories=all_dirs,
        truncated=truncated,
    )


def walk_workdir(root: str) -> WorkdirSnapshot:
    """Traverse `root` once, bounded, skipping the declared directory names."""

    if not root:
        return WorkdirSnapshot()
    resolved_root = os.path.realpath(root)
    if not os.path.isdir(resolved_root):
        return WorkdirSnapshot()
    files: dict[str, tuple[int, int]] = {}
    directories: set[str] = set()
    unread: set[str] = set()
    pending: list[tuple[str, str]] = [(resolved_root, "")]
    visited = 0
    truncated = False
    while pending and not truncated:
        absolute, relative = pending.pop()
        try:
            entries = sorted(os.scandir(absolute), key=lambda item: item.name)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            unread.add(relative)
            continue
        for entry in entries:
            if visited >= WORKDIR_TRAVERSAL_ENTRY_CEILING:
                truncated = True
                break
            visited += 1
            entry_relative = f"{relative}/{entry.name}" if relative else entry.name
            try:
                status = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                unread.add(entry_relative)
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
        unread=frozenset(unread),
    )


def _is_below(relative: str, unread: frozenset[str]) -> bool:
    return bool(unread) and (
        "" in unread
        or relative in unread
        or any(str(parent) in unread for parent in PurePosixPath(relative).parents)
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
    # Nothing is known of what is below these, so nothing there came or went.
    unread = current.unread | previous.unread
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
        truncated=truncated or bool(unread),
        changes=tuple(
            sorted(
                (
                    change
                    for change in changes
                    if change.kind is WorkdirChangeKind.FILE_MODIFIED
                    or not _is_below(change.relative_path, unread)
                ),
                key=lambda change: (change.relative_path, change.kind.value),
            )
        ),
    )


__all__ = [
    "WorkdirSnapshot",
    "list_workdir",
    "walk_workdir",
    "workdir_snapshot_delta",
]
