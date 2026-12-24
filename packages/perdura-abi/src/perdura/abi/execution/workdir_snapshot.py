"""The workdir change shape stored Step records decode, and its path form.

Nothing observes a workdir delta any more; ``WorkdirSnapshotDelta`` stays while
recorded Steps carry one. ``workdir_relative_path`` states an absolute path
relative to the Task workspace and refuses the runtime's own trees.
"""

from __future__ import annotations

from enum import StrEnum, unique
from pathlib import PurePosixPath

from perdura.abi.execution.workdir import PERDURA_ROOT_RELATIVE
from pydantic import BaseModel, ConfigDict, Field

# Directory names whose paths are never the Agent's own workspace effect.
WORKDIR_UNREPORTED_DIRECTORY_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        PERDURA_ROOT_RELATIVE,
    }
)


@unique
class WorkdirChangeKind(StrEnum):
    """What one path's `(size, mtime_ns)` comparison says happened to it.

    A directory carries only appearance and disappearance: a directory's own
    mtime moves whenever a child is added or removed, so comparing it would
    report every parent of every written file as changed. The children are
    already reported in their own right.
    """

    FILE_ADDED = "file_added"
    FILE_MODIFIED = "file_modified"
    FILE_REMOVED = "file_removed"
    DIRECTORY_ADDED = "directory_added"
    DIRECTORY_REMOVED = "directory_removed"


class WorkdirChange(BaseModel):
    """One workdir path the traversal saw appear, change size or mtime, or go.

    `size_bytes` is the size after the change, and is `None` exactly when
    there is no such size: a removed path, or a directory. It is never a
    stand-in for "the size could not be read".
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    relative_path: str = Field(min_length=1)
    kind: WorkdirChangeKind
    size_bytes: int | None = None


class WorkdirSnapshotDelta(BaseModel):
    """The workdir changes one recorded Step carries, below ``root``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: str = ""
    available: bool = False
    truncated: bool = False
    changes: tuple[WorkdirChange, ...] = ()


def workdir_relative_path(root: str, absolute_path: str) -> str | None:
    """State an absolute path relative to the workdir, or refuse it.

    ``None`` means the path is not the Task workspace's: outside ``root``, the
    root itself, or below one of the unreported directory names.
    """

    if not root:
        return None
    candidate = PurePosixPath(absolute_path)
    if not candidate.is_relative_to(PurePosixPath(root)):
        return None
    relative = candidate.relative_to(PurePosixPath(root))
    if str(relative) == ".":
        return None
    if WORKDIR_UNREPORTED_DIRECTORY_NAMES.intersection(relative.parts):
        return None
    return str(relative)


__all__ = [
    "WORKDIR_UNREPORTED_DIRECTORY_NAMES",
    "WorkdirChange",
    "WorkdirChangeKind",
    "WorkdirSnapshotDelta",
    "workdir_relative_path",
]
