"""Release the shared memory a Host of release 0.1.4 left behind.

That release passed values between the Host and a sandbox in shared memory. It
kept one directory for each sandbox, named by its namespace, with one empty
file for each segment. A Host killed during a transfer left the segments, which
live until the machine restarts, and these files are the only record of them.
"""

from __future__ import annotations

import importlib
import os
import re
import sys
from pathlib import Path
from typing import Protocol, runtime_checkable

from loguru import logger

_NAMESPACE = re.compile(r"[A-Za-z0-9_-]{22}")
_ALLOCATION = re.compile(r"[0-9a-f]{6}")
_LINUX_SHARED_MEMORY = Path("/dev/shm")  # noqa: S108 - where 0.1.4 made its segments


@runtime_checkable
class _PosixSharedMemory(Protocol):
    def shm_unlink(self, name: str, /) -> None: ...


def reclaim_shared_blob_journals(root: Path) -> None:
    """Release every segment the journal in `root` names, then the journal.

    What cannot be released is logged and stays in the journal, so the next
    start tries again; it never stops this one.
    """

    try:
        namespaces = tuple(root.iterdir())
    except FileNotFoundError:
        return
    except OSError as error:
        logger.warning("[shared_memory] cannot read the journal {}: {}", root, error)
        return
    for namespace in namespaces:
        try:
            _reclaim_namespace(namespace)
        except OSError as error:
            logger.warning(
                "[shared_memory] kept a journal of release 0.1.4; its segments use "
                "memory until this machine restarts | journal={} | error={}",
                namespace,
                error,
            )
    try:
        root.rmdir()
    except OSError as error:
        logger.debug("[shared_memory] the journal {} stays: {}", root, error)


def _reclaim_namespace(directory: Path) -> None:
    if _NAMESPACE.fullmatch(directory.name) is None:
        raise OSError("not a journal of shared memory")
    kept: list[str] = []
    for marker in directory.iterdir():
        try:
            if _ALLOCATION.fullmatch(marker.name) is None:
                raise OSError("not a shared-memory allocation")
            try:
                _unlink_segment(directory.name, f"{directory.name}_{marker.name}")
            except FileNotFoundError:
                pass
            marker.unlink()
        except OSError as error:
            kept.append(f"{marker.name}: {error}")
    if kept:
        raise OSError("; ".join(kept))
    if sys.platform == "linux":
        try:
            (_LINUX_SHARED_MEMORY / directory.name).rmdir()
        except FileNotFoundError:
            pass
    directory.rmdir()


def _unlink_segment(namespace: str, name: str) -> None:
    if sys.platform == "linux":
        os.unlink(_LINUX_SHARED_MEMORY / namespace / name)
        return
    posix_shared_memory = importlib.import_module("_posixshmem")
    if not isinstance(posix_shared_memory, _PosixSharedMemory):
        raise OSError("this Python cannot release POSIX shared memory")
    posix_shared_memory.shm_unlink(f"/{name}")
