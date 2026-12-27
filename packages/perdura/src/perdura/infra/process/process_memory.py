"""What a process and those it started hold in memory now."""

from __future__ import annotations

import psutil


def read_process_memory(pid: int | None = None) -> tuple[int, int]:
    """A process's resident bytes, this one's unless named, and its children's."""

    process = psutil.Process(pid)
    children = 0
    for child in process.children(recursive=True):
        # A child that exits mid-walk contributes nothing; it is not an error.
        try:
            children += child.memory_info().rss
        except psutil.Error:
            continue
    return process.memory_info().rss, children


__all__ = ["read_process_memory"]
