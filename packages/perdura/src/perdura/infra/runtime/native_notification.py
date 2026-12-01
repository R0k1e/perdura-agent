"""Owned OS notifications, carrying hints rather than filesystem authority.

FSEvents receives names from the OS without walking those names. Linux installs
one inotify watch at a time through a caller-held directory descriptor. Neither
backend opens an event's path, follows a directory tree, or authorizes an event.
The caller supplies the currently authorized, no-symlink Linux frontier.
"""

from __future__ import annotations

import ctypes
import errno
import os
import socket
import struct
import sys
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Self

import anyio
from anyio.to_thread import run_sync
from watchfiles import Change


@dataclass(frozen=True)
class NativeNotificationRoot:
    """Ephemeral source identity; an OS path exists only for Host routes."""

    token: str
    host_path: Path | None


@dataclass(frozen=True)
class NativeNotificationHint:
    """An untrusted OS name; ``change=None`` requests authorized comparison."""

    source_token: str | None
    relative: str | None = None
    change: Change | None = None


class _LinuxNotifications:
    def __init__(self) -> None:
        self._libc = ctypes.CDLL(None, use_errno=True)
        self._libc.inotify_init1.argtypes = [ctypes.c_int]
        self._libc.inotify_init1.restype = ctypes.c_int
        self._libc.inotify_add_watch.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        self._libc.inotify_add_watch.restype = ctypes.c_int
        self._libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        self._libc.inotify_rm_watch.restype = ctypes.c_int
        self.descriptor = int(self._libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK))
        if self.descriptor < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        self._paths: dict[int, set[tuple[str, str]]] = {}
        self._by_path: dict[tuple[str, str], int] = {}

    def watch_directory(self, token: str, relative: str, descriptor: int) -> None:
        path = (token, relative)
        # /proc/self/fd is an explicit reference to this borrowed directory, not
        # an event name or a re-resolution of the caller's physical spelling.
        # ONLYDIR | EXCL_UNLINK; content/name/attribute changes. In particular
        # ACCESS, OPEN and CLOSE_NOWRITE must not wake on our own census.
        mask = 0x01000000 | 0x04000000 | 0x00000FCE
        watch = int(
            self._libc.inotify_add_watch(
                self.descriptor, os.fsencode(f"/proc/self/fd/{descriptor}"), mask
            )
        )
        if watch < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(path))
        previous = self._by_path.get(path)
        if previous is not None and previous != watch:
            self._paths[previous].discard(path)
            if not self._paths[previous]:
                self._libc.inotify_rm_watch(self.descriptor, previous)
                del self._paths[previous]
        self._by_path[path] = watch
        self._paths.setdefault(watch, set()).add(path)

    def retain_directories(self, paths: frozenset[tuple[str, str]]) -> None:
        for watch, registered in tuple(self._paths.items()):
            for path in registered - paths:
                self._by_path.pop(path, None)
            registered.intersection_update(paths)
            if not registered:
                self._libc.inotify_rm_watch(self.descriptor, watch)
                del self._paths[watch]

    def drain(self) -> tuple[NativeNotificationHint, ...]:
        hints: list[NativeNotificationHint] = []
        while True:
            try:
                data = os.read(self.descriptor, 65536)
            except BlockingIOError:
                break
            offset = 0
            while offset < len(data):
                watch, mask, _cookie, length = struct.unpack_from("=iIII", data, offset)
                offset += 16
                name = os.fsdecode(data[offset : offset + length].split(b"\0", 1)[0])
                offset += length
                if mask & 0x00004000:  # IN_Q_OVERFLOW: names were lost.
                    hints.append(NativeNotificationHint(None))
                    continue
                roots = tuple(self._paths.get(watch, ()))
                if mask & 0x00008000:  # IN_IGNORED
                    self._paths.pop(watch, None)
                    for root in roots:
                        if self._by_path.get(root) == watch:
                            del self._by_path[root]
                for token, relative in roots:
                    if mask & (0x00000400 | 0x00000800 | 0x00002000 | 0x00008000):
                        hints.append(NativeNotificationHint(token, relative))
                    if name:
                        if mask & (0x00000100 | 0x00000080):
                            change = Change.added
                        elif mask & (0x00000200 | 0x00000040):
                            change = Change.deleted
                        else:
                            change = Change.modified
                        child = f"{relative}/{name}" if relative else name
                        hints.append(NativeNotificationHint(token, child, change))
        return tuple(hints)

    def close(self) -> None:
        os.close(self.descriptor)


_FSEVENT_CALLBACK = ctypes.CFUNCTYPE(
    None,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
)
_TIMER_CALLBACK = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)


class _MacNotifications:
    """One CFRunLoop thread, acknowledged only after FSEventStreamStart."""

    def __init__(self, roots: tuple[NativeNotificationRoot, ...]) -> None:
        self._roots = roots
        self._lock = threading.Lock()
        self._hints: deque[NativeNotificationHint] = deque()
        self._ready = threading.Event()
        self._failure: BaseException | None = None
        self._run_loop = 0
        self._cf = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        self._fs = ctypes.CDLL(
            "/System/Library/Frameworks/CoreServices.framework/CoreServices"
        )
        self._declare_functions()
        self._callback = _FSEVENT_CALLBACK(self._events)
        self._armed_callback = _TIMER_CALLBACK(self._armed)
        self._reader, self._writer = socket.socketpair()
        self._reader.setblocking(False)
        self._writer.setblocking(False)
        self.descriptor = self._reader.fileno()
        self._thread = threading.Thread(target=self._run, name="file-events")

    def _declare_functions(self) -> None:
        self._cf.CFStringCreateWithCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        self._cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        self._cf.CFArrayCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_long,
            ctypes.c_void_p,
        ]
        self._cf.CFArrayCreate.restype = ctypes.c_void_p
        self._cf.CFRunLoopGetCurrent.argtypes = []
        self._cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
        self._cf.CFRunLoopRun.argtypes = []
        self._cf.CFRunLoopRun.restype = None
        self._cf.CFRunLoopStop.argtypes = [ctypes.c_void_p]
        self._cf.CFRunLoopStop.restype = None
        self._cf.CFRetain.argtypes = [ctypes.c_void_p]
        self._cf.CFRetain.restype = ctypes.c_void_p
        self._cf.CFRunLoopTimerCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_ulong,
            ctypes.c_long,
            _TIMER_CALLBACK,
            ctypes.c_void_p,
        ]
        self._cf.CFRunLoopTimerCreate.restype = ctypes.c_void_p
        self._cf.CFRunLoopAddTimer.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        self._cf.CFRunLoopAddTimer.restype = None
        self._cf.CFRelease.argtypes = [ctypes.c_void_p]
        self._cf.CFRelease.restype = None
        self._fs.FSEventStreamCreate.argtypes = [
            ctypes.c_void_p,
            _FSEVENT_CALLBACK,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint64,
            ctypes.c_double,
            ctypes.c_uint32,
        ]
        self._fs.FSEventStreamCreate.restype = ctypes.c_void_p
        self._fs.FSEventStreamScheduleWithRunLoop.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        self._fs.FSEventStreamScheduleWithRunLoop.restype = None
        self._fs.FSEventStreamStart.argtypes = [ctypes.c_void_p]
        self._fs.FSEventStreamStart.restype = ctypes.c_bool
        # CDLL[name] creates an uncached function object. Declare the actual
        # cached attributes used below, so stream pointers never default to int.
        for function in (
            self._fs.FSEventStreamStop,
            self._fs.FSEventStreamInvalidate,
            self._fs.FSEventStreamRelease,
        ):
            function.argtypes = [ctypes.c_void_p]
            function.restype = None

    def start(self) -> None:
        self._thread.start()
        self._ready.wait()
        if self._failure is not None:
            raise self._failure

    def _run(self) -> None:
        strings: list[int] = []
        array = 0
        stream = 0
        timer = 0
        try:
            for root in dict.fromkeys(item.host_path for item in self._roots):
                if root is None:
                    raise OSError(errno.ENOTSUP, "FSEvents requires a Host route")
                value = self._cf.CFStringCreateWithCString(
                    None, os.fsencode(root), 0x08000100
                )
                if not value:
                    raise OSError(errno.ENOMEM, "Cannot allocate FSEvents root")
                strings.append(int(value))
            values = (ctypes.c_void_p * len(strings))(*strings)
            array = int(self._cf.CFArrayCreate(None, values, len(strings), None) or 0)
            if not array:
                raise OSError(errno.ENOMEM, "Cannot allocate FSEvents roots")
            # SinceNow; NoDefer | WatchRoot | FileEvents. No caller-side scan.
            stream = int(
                self._fs.FSEventStreamCreate(
                    None,
                    self._callback,
                    None,
                    array,
                    (1 << 64) - 1,
                    0.0,
                    0x02 | 0x04 | 0x10,
                )
                or 0
            )
            if not stream:
                raise OSError(errno.EIO, "Cannot create FSEvents stream")
            self._run_loop = int(self._cf.CFRunLoopGetCurrent())
            self._cf.CFRetain(self._run_loop)
            mode = ctypes.c_void_p.in_dll(self._cf, "kCFRunLoopDefaultMode")
            self._fs.FSEventStreamScheduleWithRunLoop(stream, self._run_loop, mode)
            if not self._fs.FSEventStreamStart(stream):
                raise OSError(errno.EIO, "Cannot start FSEvents stream")
            # Signal from inside the running loop. Signalling before Run would
            # permit Stop to race ahead of Run and leave close's join parked.
            timer = int(
                self._cf.CFRunLoopTimerCreate(
                    None, 0.0, 0.0, 0, 0, self._armed_callback, None
                )
                or 0
            )
            if not timer:
                raise OSError(errno.ENOMEM, "Cannot acknowledge FSEvents readiness")
            self._cf.CFRunLoopAddTimer(self._run_loop, timer, mode)
            self._cf.CFRunLoopRun()
        except BaseException as error:
            self._failure = error
            self._push(NativeNotificationHint(None))
        finally:
            if stream:
                self._fs.FSEventStreamStop(stream)
                self._fs.FSEventStreamInvalidate(stream)
                self._fs.FSEventStreamRelease(stream)
            if array:
                self._cf.CFRelease(array)
            for value in strings:
                self._cf.CFRelease(value)
            if timer:
                self._cf.CFRelease(timer)
            self._ready.set()

    def _armed(self, timer: int, info: int) -> None:
        del timer, info
        self._ready.set()

    def _events(
        self,
        stream: int,
        info: int,
        count: int,
        paths: int,
        flags: int,
        identifiers: int,
    ) -> None:
        del stream, info, identifiers
        try:
            pointers = struct.iter_unpack(
                "@P", ctypes.string_at(paths, count * ctypes.sizeof(ctypes.c_void_p))
            )
            event_flags = struct.iter_unpack("=I", ctypes.string_at(flags, count * 4))
            for (pointer,), (flag,) in zip(pointers, event_flags, strict=True):
                if flag & (0x01 | 0x02 | 0x04 | 0x20 | 0x40 | 0x80):
                    # Coalescing may name an ancestor of every registered root.
                    self._push(NativeNotificationHint(None))
                    continue
                path = Path(os.fsdecode(ctypes.string_at(pointer)))
                if not path.is_absolute() or ".." in path.parts:
                    continue
                for root in self._roots:
                    physical = root.host_path
                    if physical is None or not path.is_relative_to(physical):
                        continue
                    relative = path.relative_to(physical).as_posix()
                    relative = "" if relative == "." else relative
                    if flag & 0x800:
                        self._push(NativeNotificationHint(root.token, relative))
                    elif flag & 0x100:
                        self._push(
                            NativeNotificationHint(root.token, relative, Change.added)
                        )
                    elif flag & 0x200:
                        self._push(
                            NativeNotificationHint(root.token, relative, Change.deleted)
                        )
                    else:
                        self._push(
                            NativeNotificationHint(
                                root.token, relative, Change.modified
                            )
                        )
        except BaseException as error:
            self._failure = error
            self._push(NativeNotificationHint(None))

    def _push(self, hint: NativeNotificationHint) -> None:
        with self._lock:
            self._hints.append(hint)
        try:
            self._writer.send(b"\0")
        except BlockingIOError:
            pass  # An unread wake already makes the complete queue readable.

    def drain(self) -> tuple[NativeNotificationHint, ...]:
        while True:
            try:
                self._reader.recv(65536)
            except BlockingIOError:
                break
        with self._lock:
            hints = tuple(self._hints)
            self._hints.clear()
        if self._failure is not None:
            raise self._failure
        return hints

    def close(self) -> None:
        if self._thread.ident is not None:
            if self._run_loop:
                self._cf.CFRunLoopStop(self._run_loop)
            self._thread.join()
        if self._run_loop:
            self._cf.CFRelease(self._run_loop)
        self._reader.close()
        self._writer.close()


class NativeNotifications:
    """A live notification resource; every received name remains untrusted."""

    def __init__(self, roots: tuple[NativeNotificationRoot, ...]) -> None:
        if (
            not roots
            or any(
                not root.token
                or (root.host_path is not None and not root.host_path.is_absolute())
                for root in roots
            )
            or len({root.token for root in roots}) != len(roots)
        ):
            raise ValueError("Native notifications require unique source roots")
        self._roots = roots
        if sys.platform == "darwin":
            self._backend = _MacNotifications(roots)
        elif sys.platform == "linux":
            self._backend = _LinuxNotifications()
        else:
            raise OSError(errno.ENOTSUP, "Native file notifications unavailable")
        self._closed = False
        self._started = False

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def start(self) -> None:
        if self._closed or self._started:
            raise RuntimeError("Native notification resource is not fresh")
        self._started = True
        try:
            if isinstance(self._backend, _MacNotifications):
                await run_sync(self._backend.start)
        except BaseException:
            await self.aclose()
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    def watch_directory(self, token: str, relative: str, descriptor: int) -> None:
        if self._closed or not self._started:
            raise RuntimeError("Native notification resource is not running")
        if token not in {root.token for root in self._roots}:
            raise ValueError("Notification frontier leaves its declared roots")
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or "\x00" in relative:
            raise ValueError("Notification frontier must stay source-relative")
        if isinstance(self._backend, _LinuxNotifications):
            self._backend.watch_directory(token, relative, descriptor)

    def retain_directories(self, paths: frozenset[tuple[str, str]]) -> None:
        if isinstance(self._backend, _LinuxNotifications):
            self._backend.retain_directories(paths)

    async def receive(self) -> tuple[NativeNotificationHint, ...]:
        if self._closed or not self._started:
            raise RuntimeError("Native notification resource is not running")
        await anyio.wait_readable(self._backend.descriptor)
        return self._backend.drain()

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            with anyio.CancelScope(shield=True):
                await run_sync(self._backend.close)


__all__ = ["NativeNotificationHint", "NativeNotificationRoot", "NativeNotifications"]
