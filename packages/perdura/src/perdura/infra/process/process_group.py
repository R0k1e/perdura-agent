"""Signal a process group whose leader the caller spawned and has not reaped.

A group is named by the leader's pid, recorded when the leader was spawned,
never looked up later: by then the leader may be a zombie, or reaped and its
pid reused. It takes pids rather than a process object whose signal method
polls first: a poll could reap the leader out from under its exit watcher.
"""

from __future__ import annotations

import os


def signal_group_or_leader(group: int, leader_pid: int, signal_number: int) -> None:
    """Signal `group`, or its leader alone if nothing in the group can be reached.

    `killpg` refuses a group none of whose members it could signal: macOS
    answers EPERM when the group holds only a zombie, and both macOS and Linux
    answer ESRCH once nothing is left in it. Neither errno tells an exited
    group from a live one owned by someone else, so the leader decides. The
    caller has not reaped it, so its pid still names it: a zombie accepts the
    signal, a reaped leader answers ESRCH, and both mean the group has already
    exited. A live leader that refuses raises its PermissionError to the caller.
    """
    try:
        os.killpg(group, signal_number)
        return
    except (ProcessLookupError, PermissionError):
        pass
    try:
        os.kill(leader_pid, signal_number)
    except ProcessLookupError:
        return


__all__ = ["signal_group_or_leader"]
