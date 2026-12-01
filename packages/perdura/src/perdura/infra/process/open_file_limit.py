"""Raise the Host's soft open-file limit before it opens Contexts.

Every open Context holds descriptors: its sandbox process pipes, IPC sockets,
package and shell subprocesses and filesystem watches. A process launched from
macOS launchd starts with a soft limit of 256, and many shells start with 1024,
far below what a Host with dozens of open Contexts needs while the hard limit
allows much more. The Host raises its soft limit once at start toward the hard
limit, bounded so that the descriptor table every child inherits stays small
enough for tools that walk it on start.
"""

from __future__ import annotations

import resource
from dataclasses import dataclass

# Enough for hundreds of open Contexts; a larger soft limit only slows children
# that close every possible descriptor when they start.
HOST_OPEN_FILE_TARGET = 65_536
# macOS refuses an unlimited RLIMIT_NOFILE and any value above
# kern.maxfilesperproc; OPEN_MAX is the value every macOS release accepts.
_DARWIN_OPEN_MAX = 10_240


@dataclass(frozen=True, slots=True)
class OpenFileLimit:
    """The soft open-file limit before and after the Host raised it."""

    before: int
    after: int
    hard: int


def raise_open_file_limit() -> OpenFileLimit:
    """Raise the soft RLIMIT_NOFILE toward the hard limit; never lower it."""

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == resource.RLIM_INFINITY:
        return OpenFileLimit(before=soft, after=soft, hard=hard)
    target = (
        HOST_OPEN_FILE_TARGET
        if hard == resource.RLIM_INFINITY
        else min(hard, HOST_OPEN_FILE_TARGET)
    )
    for candidate in (target, min(target, _DARWIN_OPEN_MAX)):
        if candidate <= soft:
            break
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (candidate, hard))
        except (ValueError, OSError):
            continue
        return OpenFileLimit(before=soft, after=candidate, hard=hard)
    return OpenFileLimit(before=soft, after=soft, hard=hard)


__all__ = ["HOST_OPEN_FILE_TARGET", "OpenFileLimit", "raise_open_file_limit"]
