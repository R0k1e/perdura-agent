"""One CodeRun's workdir change delta, observed by metadata rather than content.

The Python interception layer (`perdura.infra.runtime.sandbox.patches`) sees
whole-file content for writes that cross a patched Python name. A file written
by a subprocess -- a shell `cp`, a `git checkout` -- crosses no such name and
is invisible to it. This module carries the independent observation that closes
that gap: one `scandir` traversal of the workspace per CodeRun settlement,
compared against the previous traversal by `(size, mtime_ns)`.

The traversal skips five directory names: `.git`, `.venv`, `node_modules`,
`__pycache__`, and `PERDURA_ROOT_RELATIVE` (`.perdura`), so build noise and
runtime-owned files are never reported as the Agent's own effect.
"""

from __future__ import annotations

from enum import StrEnum, unique
from pathlib import PurePosixPath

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


@unique
class WorkdirChangeKind(StrEnum):
    """What one path's `(size, mtime_ns)` comparison says happened to it."""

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
    """What one settlement's traversal saw, and which of its bounds it reached."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: str = ""
    available: bool = False
    truncated: bool = False
    changes: tuple[WorkdirChange, ...] = ()


def workdir_relative_path(root: str, absolute_path: str) -> str | None:
    """State an absolute path in the relative form the delta uses, or refuse it.

    `None` means the path is not in the workspace or lies under one of the
    skipped directory names, so runtime writes outside the workspace and
    runtime-owned subtrees never enter a write receipt.
    """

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


__all__ = [
    "WORKDIR_TRAVERSAL_ENTRY_CEILING",
    "WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES",
    "WorkdirChange",
    "WorkdirChangeKind",
    "WorkdirSnapshotDelta",
    "workdir_relative_path",
]
