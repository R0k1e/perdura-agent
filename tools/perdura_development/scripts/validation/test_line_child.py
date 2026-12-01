"""Observe the lines a product process started during a recording run executes.

A recording run copies this file into its children directory and writes a
`.pth` start hook into the prepared environment that names that directory.
Every interpreter of the environment that processes `site` then loads this
file and observes itself while the directory exists. No environment variable
carries the directory: Host processes may be started with a reduced
environment, and nothing is forwarded into the sandbox, which starts with
`-I -S` and is never observed. It must import nothing beyond the standard
library.

Each process appends to its own file through a shared memory map: a process
that ends by SIGKILL loses any buffer but not a mapped file's pages, and a
record costs no system call. Unwritten space stays zero. The records are:

- `H <json>`: pid, parent chain and start time, which attribute the process
  to the test worker that started it;
- `F <index> <sha256> <path>`: a source file it executed, with its content
  digest, so a copy outside the repository (a Plugin's cache entry) is matched
  to the repository file it was copied from;
- `L <index> <line>`: a line it executed, reported once per process;
- `S <pid> <kind> <executable>`: a product interpreter (`python`) or launcher
  (`uv`) it started, which must leave an observation of its own or appear as
  the parent of one.

A pytest process of the recording run abandons its observer: the run's line
collector observes it.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import mmap
import os
import subprocess
import sys
import time
from types import CodeType

OBSERVER_MODULE = "perdura_test_line_observer"
SPARE_ARGUMENT = "--spare"
# Tool 4 is the line collector's id in a pytest process; a product process
# has no collector, and tool 3 is the unit observer's, so either is free.
_TOOL_IDS = (4, 3)
_ANCESTOR_DEPTH = 64

# Bound at start, so the observer's own reads never pass through a patched
# file access a product process installs later.
_open = os.open
_read = os.read
_close = os.close
_fstat = os.fstat
_realpath = os.path.realpath
_truncate = os.ftruncate


def _digest(path: str) -> str:
    descriptor = _open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        return hashlib.sha256(_read(descriptor, _fstat(descriptor).st_size)).hexdigest()
    finally:
        _close(descriptor)


_CHUNK = 1 << 22


class _MappedLog:
    """An append-only file written through a shared memory map."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._file = _open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        self._size = _CHUNK
        _truncate(self._file, self._size)
        self._map = mmap.mmap(self._file, self._size)
        self._at = 0

    def write(self, data: bytes) -> None:
        end = self._at + len(data)
        if end > self._size:
            size = max(self._size * 2, end)
            _truncate(self._file, size)
            self._map.close()
            self._map = mmap.mmap(self._file, size)
            self._size = size
        self._map[self._at : end] = data
        self._at = end

    def discard(self) -> None:
        self._map.close()
        _close(self._file)
        os.unlink(self.path)


def must_observe(arguments: list[str]) -> bool:
    """Whether a Python started with `arguments` loads the observer.

    One that processes `site` runs the prepared environment's hook. One that
    does not (`-S`, `-I`), such as the sandbox's isolated bootstrap, runs no
    hook; product modules it can load are judged by import selection instead.
    """
    options: set[str] = set()
    for argument in arguments[1:]:
        if not argument.startswith("-") or argument in {"-c", "-m"}:
            break
        options.update(argument[1:])
    if SPARE_ARGUMENT in arguments:
        return False
    return not options & {"S", "I"}


def _parent(pid: int) -> int | None:
    if sys.platform == "linux":
        try:
            with open(f"/proc/{pid}/stat", "rb") as stat:
                text = stat.read()
        except OSError:
            return None
        # The command name may hold spaces; the state follows its last `)`.
        fields = text[text.rindex(b")") + 2 :].split()
        return int(fields[1])
    if sys.platform == "darwin":
        return _darwin_parent(pid)
    return None


_PROC_PIDTBSDINFO = 3
_BSDINFO_SIZE = 136
_libproc: ctypes.CDLL | None = None


def _darwin_parent(pid: int) -> int | None:
    global _libproc
    if _libproc is None:
        _libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    buffer = ctypes.create_string_buffer(_BSDINFO_SIZE)
    written = _libproc.proc_pidinfo(
        ctypes.c_int(pid),
        ctypes.c_int(_PROC_PIDTBSDINFO),
        ctypes.c_uint64(0),
        buffer,
        ctypes.c_int(_BSDINFO_SIZE),
    )
    if written < 20:
        return None
    # struct proc_bsdinfo: flags, status, xstatus, pid, ppid (uint32 each).
    return int.from_bytes(buffer.raw[16:20], sys.byteorder)


def ancestors() -> list[int]:
    """This process's parent chain, nearest first, as far as it can be read."""
    chain: list[int] = []
    pid = os.getppid()
    while pid > 1 and len(chain) < _ANCESTOR_DEPTH:
        chain.append(pid)
        parent = _parent(pid)
        if parent is None or parent == pid:
            break
        pid = parent
    return chain


def _ignored_roots() -> tuple[str, ...]:
    prefixes = (sys.base_prefix, sys.base_exec_prefix)
    roots = {*map(_realpath, prefixes), *map(os.path.normpath, prefixes)}
    return tuple(root + os.sep for root in roots)


def _product_copy(path: str) -> bool:
    site = f"{os.sep}site-packages{os.sep}"
    if site in path:
        return f"{site}perdura{os.sep}" in path
    return True


def launched_kind(program: object, argv: object) -> str | None:
    """`python` or `uv` for a start that must be observed, otherwise None."""
    listed = list(argv) if isinstance(argv, (list, tuple)) else [argv]
    values = [os.fsdecode(value) for value in listed if isinstance(value, (str, bytes))]
    executable = (
        os.fsdecode(program)
        if isinstance(program, (str, bytes))
        else (values[0] if values else "")
    )
    name = os.path.basename(executable)
    if name == "uv":
        return "uv"
    if name == "perdura" or (name.startswith("python") and must_observe(values)):
        return "python"
    return None


class Observer:
    """One process's observation, written below the run's children directory."""

    def __init__(self, directory: str) -> None:
        self._directory = directory
        self._log: _MappedLog | None = None
        self._files: dict[str, int | None] = {}
        self._next_index = 0
        self._own = _realpath(__file__)
        self._ignored = _ignored_roots()
        self._tool: int | None = None
        self._unavailable: str | None = None
        self._abandoned = False

    def _emit(self, record: bytes) -> None:
        log = self._log
        if log is not None:
            log.write(record)

    def _file_index(self, filename: str) -> int | None:
        index = self._files.get(filename, -1)
        if index != -1:
            return index
        index = None
        try:
            # Pure normalization: a product process may patch `os.lstat`.
            path = os.path.normpath(filename)
            if (
                path.endswith(".py")
                and path != self._own
                and not path.startswith(self._ignored)
                and _product_copy(path)
            ):
                digest = _digest(path)
                index = self._next_index
                self._next_index += 1
                self._emit(f"F {index} {digest} {path}\n".encode())
        except OSError:
            index = None
        self._files[filename] = index
        return index

    def _line(self, code: CodeType, line: int) -> object:
        # Keyed by file name: a code object's hash covers its constants, which
        # for a large literal table costs more than the event itself.
        index = self._file_index(code.co_filename)
        if index is not None:
            self._emit(b"L %d %d\n" % (index, line))
        return sys.monitoring.DISABLE

    def start(self) -> None:
        self._open_file()
        monitoring = sys.monitoring
        for tool in _TOOL_IDS:
            try:
                monitoring.use_tool_id(tool, "perdura-test-lines-child")
            except ValueError:
                continue
            self._tool = tool
            break
        if self._tool is None:
            self._unavailable = "no free monitoring tool id"
            self._header()
            return
        self._header()
        monitoring.register_callback(self._tool, monitoring.events.LINE, self._line)
        monitoring.set_events(self._tool, monitoring.events.LINE)
        self._observe_spawns()
        os.register_at_fork(after_in_child=self._forked)

    def abandon(self) -> None:
        """Stop observing and remove this process's file; its collector observes it."""
        self._abandoned = True
        if self._tool is not None:
            monitoring = sys.monitoring
            monitoring.set_events(self._tool, 0)
            monitoring.register_callback(self._tool, monitoring.events.LINE, None)
            monitoring.free_tool_id(self._tool)
            self._tool = None
        log, self._log = self._log, None
        if log is not None:
            try:
                log.discard()
            except OSError:
                pass

    def _open_file(self) -> None:
        path = os.path.join(
            self._directory, f"c-{os.getpid()}-{time.monotonic_ns()}.lines"
        )
        self._log = _MappedLog(path)

    def _header(self) -> None:
        header = {
            "pid": os.getpid(),
            "ancestors": ancestors(),
            "started": time.time(),
            "unavailable": self._unavailable,
        }
        self._emit(f"H {json.dumps(header)}\n".encode())

    def _forked(self) -> None:
        if self._abandoned:
            return
        # The parent's map is shared with this process; never write to it.
        self._log = None
        self._files = {}
        self._next_index = 0
        try:
            self._open_file()
            self._header()
        except OSError:
            self._log = None
        if self._tool is not None:
            # Every line this process runs is reported again in its own file.
            sys.monitoring.restart_events()

    def _spawned(self, executable: object, argv: object, pid: object) -> None:
        if not isinstance(pid, int) or self._abandoned:
            return
        kind = launched_kind(executable, argv)
        if kind is not None:
            self._emit(f"S {pid} {kind} {os.fsdecode(str(executable))}\n".encode())

    def _observe_spawns(self) -> None:
        observer = self
        execute = getattr(subprocess.Popen, "_execute_child")  # noqa: B009

        def execute_child(
            popen: subprocess.Popen[bytes],
            args: object,
            executable: object,
            *rest: object,
            **keywords: object,
        ) -> None:
            execute(popen, args, executable, *rest, **keywords)
            try:
                observer._spawned(executable, args, popen.pid)
            except Exception:  # noqa: S110 -- observation never fails the process
                pass

        setattr(subprocess.Popen, "_execute_child", execute_child)  # noqa: B010
        for name in ("posix_spawn", "posix_spawnp"):
            original = getattr(os, name, None)
            if original is None:
                continue

            def spawn(
                path: object,
                argv: object,
                *rest: object,
                _original=original,
                **keywords: object,
            ) -> int:
                pid = _original(path, argv, *rest, **keywords)
                try:
                    observer._spawned(path, argv, pid)
                except Exception:  # noqa: S110 -- observation never fails the process
                    pass
                return pid

            setattr(os, name, spawn)


_OBSERVER: Observer | None = None


def start(directory: str) -> Observer:
    global _OBSERVER
    observer = Observer(directory)
    observer.start()
    _OBSERVER = observer
    return observer


def current() -> Observer | None:
    return _OBSERVER
