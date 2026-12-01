"""One Step's workdir change delta, observed by metadata rather than content.

The Python interception layer (`perdura.infra.runtime.sandbox.patches`) sees
whole-file content but only for writes that cross a patched Python name. A
file written by a subprocess -- a shell `cp`, a `git checkout` -- crosses no
such name and is invisible to it. This module carries the second, independent
observation that closes half of that hole: one `scandir` traversal of the Task
workdir per Step, compared against the previous Step's traversal by
`(size, mtime_ns)`.

What it buys is a path and a size, never content, and a consumer must say so
rather than presenting a size as if it were a reading. What it costs is one
pass at Step end -- no inotify instance, no resident watch descriptor, no
polling loop, no background thread. A Job holds at most one filesystem watch
and only while a `FileEventSource` subscription asks for it, so most Tasks
have no watch to read, and every Task needs this delta.

The traversal skips five directory names. Four (`.git`, `.venv`,
`node_modules`, `__pycache__`) are ordinary build and tool noise. The fifth,
`PERDURA_ROOT_RELATIVE`, is there for a different reason: it is the Task's
`me.taskdir` root, it holds runtime-owned Plugin and Plugin-data
trees, and walking it would report the runtime's own churn as the Agent's own
effect.

That scope is the whole receipt's, not the traversal's alone.
`workdir_relative_path` is where it is decided, and a consumer joining the two
sources puts the capture side through it too: the interception layer ledgers
every write it sees, including ones the runtime makes on the Agent's behalf
outside the workdir, and reporting those would attribute the runtime's effect
to the Agent's Step. Two sources describing one tree is also what lets a count
over them mean a single thing.
"""

from __future__ import annotations

from enum import StrEnum, unique
from pathlib import PurePosixPath

from perdura.abi.execution.workdir import PERDURA_ROOT_RELATIVE
from pydantic import BaseModel, ConfigDict, Field

# Directory names the per-Step traversal never descends into. Named once here
# rather than at the walk, because the `.perdura` entry is a contract term
# and not a tuning
# knob: its literal comes from the workdir vocabulary module rather than being
# restated.
WORKDIR_TRAVERSAL_SKIPPED_DIRECTORY_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        PERDURA_ROOT_RELATIVE,
    }
)

# The traversal stops after this many visited entries and says so. A bound on
# the walk, entirely separate from any bound a consumer places on how much of
# the resulting delta it renders: a short receipt must never leave a reader
# guessing which of the two bounds produced it.
WORKDIR_TRAVERSAL_ENTRY_CEILING = 20_000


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
    """What one Step's traversal saw, and which of its bounds it reached.

    `available` is false when this Step had no previous snapshot to compare
    against -- the first Step of a residency. The snapshot lives in the
    sandbox residency and survives nothing, which is deliberate: this delta
    adds no durable partition and no persistent authority. An unavailable
    delta states that fact rather than reporting the entire workdir as newly
    written.

    `truncated` is true when the walk stopped at
    `WORKDIR_TRAVERSAL_ENTRY_CEILING`. `root` is the absolute Task workdir the
    relative paths in `changes` hang from, carried so a consumer can state a
    capture-side absolute path in the same relative form without re-deriving a
    workdir it does not hold.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: str = ""
    available: bool = False
    truncated: bool = False
    changes: tuple[WorkdirChange, ...] = ()


def workdir_relative_path(root: str, absolute_path: str) -> str | None:
    """State an absolute path in the relative form the delta uses, or refuse it.

    The two sources a receipt joins spell the same tree differently: the
    interception layer records an absolute resolved path, and this traversal
    records a workdir-relative one. One form has to win for the two to be
    matched at all, and the relative one wins because it is also the form a
    reader can act on.

    `None` means the path is not in the Task workspace at all, and refusing it
    is the point rather than a limitation. The interception layer ledgers
    every write it sees, including ones the runtime itself makes on the
    Agent's behalf into roots outside the workdir -- `file.show`'s own media
    materialization under the runtime artifacts root is the case that proved
    it. Reporting those would attribute the runtime's writes to the Agent's
    Step, and, for shown media, would carry bytes into the Agent's prompt that
    `file.show` delivers only as a media block. A path under one of the traversal's
    skipped names is refused for the same reason on the same terms, so the
    receipt's two sources describe exactly the same tree and its counts mean
    one thing.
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
