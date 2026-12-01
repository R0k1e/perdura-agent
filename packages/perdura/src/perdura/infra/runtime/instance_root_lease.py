"""One sticky identity lease for a validated Host Instance directory."""

from __future__ import annotations

import asyncio
import os
import select
import stat
import sys
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from threading import Lock, get_ident
from typing import Protocol

import anyio
from loguru import logger
from perdura.app.runtime_availability import InstanceRootUnavailableError
from perdura.infra.persistence.instance.store_layout import instance_fixed_directories
from perdura.primitive.durable_io import hold_directories

# What can make the root path name another directory or none: an entry of a
# directory on the path changing (the root or an ancestor renamed, deleted or
# replaced, a symlink on the path swapped), or one of them going away.
_KERNEL_VNODES = sys.platform == "darwin"
_PATH_CHANGES = (
    getattr(select, "KQ_NOTE_DELETE", 0)
    | getattr(select, "KQ_NOTE_RENAME", 0)
    | getattr(select, "KQ_NOTE_REVOKE", 0)
)
_ENTRY_CHANGES = getattr(select, "KQ_NOTE_WRITE", 0)
_EVENT_ONLY = getattr(os, "O_EVTONLY", os.O_RDONLY)


class _VnodeQueue(Protocol):
    """The part of a Darwin kqueue the lease uses, nameable on every platform."""

    def fileno(self) -> int: ...

    def close(self) -> None: ...


class InstanceRootLease:
    """Hold the root and fail every later read once its path names another.

    Where the kernel reports vnode changes (kqueue), the lease holds the root
    and every directory on its path and checks the path's identity again only
    when one of them reports a change, instead of stating the path at every
    read. Elsewhere it states the path at every read. ``on_lost`` hears the
    loss once, on the loop that opened the lease.

    While open it also holds the root and its fixed directories against
    recreation: no writer in this process brings them back once removed,
    including a writer whose read ran before the lease observed the loss.
    """

    def __init__(
        self,
        root: Path,
        *,
        on_lost: Callable[[InstanceRootUnavailableError], None] | None = None,
    ) -> None:
        self._root = root
        self._on_lost = on_lost
        self._loop = asyncio.get_running_loop()
        self._thread = get_ident()
        self._availability_lock = Lock()
        self._descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        observed = os.fstat(self._descriptor)
        if not stat.S_ISDIR(observed.st_mode):
            os.close(self._descriptor)
            raise ValueError("The validated Instance root must be a directory")
        self._identity = (observed.st_dev, observed.st_ino)
        self._held = ExitStack()
        self.invalidated = anyio.Event()
        self.released = anyio.Event()
        self._failure: InstanceRootUnavailableError | None = None
        self._kqueue: _VnodeQueue | None = None
        self._watched: list[int] = []
        if _KERNEL_VNODES:
            self._watch_path()
        self._held.enter_context(
            hold_directories((root, *instance_fixed_directories(root)))
        )

    def _watch_path(self) -> None:
        """Register the root and every directory on its path before trusting it."""

        if sys.platform != "darwin":
            return
        absolute = self._root.absolute()
        directories = [*reversed(absolute.parents)]
        kqueue = select.kqueue()
        try:
            changes: list[select.kevent] = []
            for directory in directories:
                descriptor = os.open(directory, _EVENT_ONLY | os.O_DIRECTORY)
                self._watched.append(descriptor)
                changes.append(_vnode_event(descriptor, _PATH_CHANGES | _ENTRY_CHANGES))
            descriptor = os.open(absolute, _EVENT_ONLY | os.O_DIRECTORY)
            self._watched.append(descriptor)
            changes.append(_vnode_event(descriptor, _PATH_CHANGES))
            kqueue.control(changes, 0, 0)
            self._loop.add_reader(kqueue.fileno(), self._path_changed)
        except BaseException:
            kqueue.close()
            self._close_watched()
            raise
        self._kqueue = kqueue
        # A change between opening the root and arming the path is not
        # reported; one comparison after arming closes that window.
        with self._availability_lock:
            self._observe()

    def _path_changed(self) -> None:
        kqueue = self._kqueue
        if sys.platform != "darwin" or not isinstance(kqueue, select.kqueue):
            return
        try:
            kqueue.control(None, 64, 0)
        except OSError:
            pass
        with self._availability_lock:
            self._observe()

    def __enter__(self) -> InstanceRootLease:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        with self._availability_lock:
            kqueue = self._kqueue
            self._kqueue = None
            if kqueue is not None:
                if not self._loop.is_closed():
                    self._loop.remove_reader(kqueue.fileno())
                kqueue.close()
            self._close_watched()
            if self._descriptor >= 0:
                os.close(self._descriptor)
                self._descriptor = -1
            self._held.close()

    def _close_watched(self) -> None:
        for descriptor in self._watched:
            os.close(descriptor)
        self._watched.clear()

    @property
    def failure(self) -> InstanceRootUnavailableError | None:
        self.available()
        return self._failure

    def available(self) -> bool:
        with self._availability_lock:
            if (
                self._kqueue is not None
                and self._failure is None
                and self._descriptor >= 0
            ):
                return True
            return self._observe()

    def _observe(self) -> bool:
        if self._failure is not None:
            return False
        try:
            if self._descriptor < 0:
                raise OSError("Instance root lease is closed")
            observed = self._root.stat()
            same = (
                stat.S_ISDIR(observed.st_mode)
                and (observed.st_dev, observed.st_ino) == self._identity
            )
        except OSError:
            same = False
        if not same:
            failure = InstanceRootUnavailableError(
                "The Instance directory was lost or replaced."
            )
            self._failure = failure
            if get_ident() == self._thread:
                self.invalidated.set()
            else:
                self._loop.call_soon_threadsafe(self.invalidated.set)
            if self._on_lost is not None:
                # Scheduled, not called: this read holds the availability lock.
                self._loop.call_soon_threadsafe(self._on_lost, failure)
            logger.error("[instance_root] durable authority lost")
        return same

    def require(self) -> None:
        if not self.available():
            raise self._failure_or_error()

    def _failure_or_error(self) -> InstanceRootUnavailableError:
        failure = self._failure
        if failure is None:
            raise RuntimeError("Instance root failure was not recorded")
        return failure


if sys.platform == "darwin":

    def _vnode_event(descriptor: int, flags: int) -> select.kevent:
        return select.kevent(
            descriptor,
            filter=select.KQ_FILTER_VNODE,
            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
            fflags=flags,
        )
