"""Stdlib flock-based shared/exclusive lease locks for Instance cache entries.

Shared between ``instance_cache`` (Host cache management and reclamation) and
``module_loader`` (read-only consumers such as the sandbox process) so holding
an existing cache entry pulls in no Host root lease, persistence layout, or
third-party locking package.
"""

from __future__ import annotations

import errno
import fcntl
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

LOCK_SUFFIX = ".lock"
# An exclusive holder only removes or rebuilds one entry, so a shared holder
# waits for milliseconds; the bound turns a wedged holder into an error.
SHARED_LOCK_WAIT_SECONDS = 30.0
_LOCK_RETRY_SECONDS = 0.01


class CacheEntryLockTimeout(RuntimeError):
    """A shared hold waited longer than its bound for an exclusive holder."""

    def __init__(self, *, lock: Path, waited_seconds: float) -> None:
        super().__init__(
            "location=CacheArea.hold "
            "cause=a cache entry lock stayed exclusively held "
            f"context=lock={lock!s} waited_seconds={waited_seconds} "
            "expected=an exclusive holder releases within the bound"
        )
        self.lock = lock


@contextmanager
def hold_existing_cache_entry(entry: Path, lock_path: Path) -> Iterator[Path]:
    """Retain a verified entry beyond the lifetime of its originating cache."""

    if lock_path != entry.with_name(f"{entry.name}{LOCK_SUFFIX}"):
        raise ValueError("An existing cache entry requires its own lease lock")
    stream = acquire_shared_lock(lock_path, create=False)
    try:
        if not entry.is_dir():
            raise FileNotFoundError(f"The held cache entry is absent: {entry!s}")
        yield entry
    finally:
        release_file_lock(stream)


def acquire_shared_lock(
    lock_path: Path,
    *,
    create: bool,
    require_available: Callable[[], None] | None = None,
) -> BinaryIO:
    started = time.monotonic()
    while True:
        if require_available is not None:
            require_available()
        try:
            stream = try_lock_file(lock_path, shared=True, create=create)
        except FileNotFoundError:
            if not create:
                raise
            # The cache area itself can have been discarded since it opened.
            # Recreate only the area, beneath the still-owned cache root.
            lock_path.parent.mkdir(exist_ok=True)
            stream = None
        if stream is not None:
            return stream
        waited = time.monotonic() - started
        if waited > SHARED_LOCK_WAIT_SECONDS:
            raise CacheEntryLockTimeout(lock=lock_path, waited_seconds=waited)
        time.sleep(_LOCK_RETRY_SECONDS)


def try_lock_file(path: Path, *, shared: bool, create: bool) -> BinaryIO | None:
    """Take one non-blocking flock on the file that is at `path` now.

    A reclaimer removes a lock file while it holds it exclusively, so a stream
    opened before that removal can be locked after it; such a lock guards
    nothing, and the attempt is repeated against the file now at the path.
    Existing-entry consumers only read the publisher's lock file; they cannot
    create a replacement for an entry whose lease authority has disappeared.
    """

    flags = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    stream = path.open("a+b" if create else "rb")
    try:
        fcntl.flock(stream.fileno(), flags)
    except OSError as error:
        stream.close()
        if error.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return None
        raise
    try:
        opened = os.fstat(stream.fileno())
        current = os.stat(path)
    except FileNotFoundError:
        release_file_lock(stream)
        return None
    except BaseException:
        release_file_lock(stream)
        raise
    if (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino):
        return stream
    release_file_lock(stream)
    return None


def release_file_lock(stream: BinaryIO) -> None:
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        stream.close()


__all__ = [
    "LOCK_SUFFIX",
    "SHARED_LOCK_WAIT_SECONDS",
    "CacheEntryLockTimeout",
    "acquire_shared_lock",
    "hold_existing_cache_entry",
    "release_file_lock",
    "try_lock_file",
]
