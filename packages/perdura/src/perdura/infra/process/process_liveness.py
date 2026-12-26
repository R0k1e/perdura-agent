"""Cross-platform "is this still the same live process" check.

Built on ``psutil`` (already a pinned dependency, already used by
``infra.diagnostics.runtime_stats``/``net_port``) rather than a hand-rolled
``/proc`` parser, so it works identically on the Linux and macOS hosts this
repository already supports. A raw pid is not a stable identity: the OS may
reuse it for an unrelated process. Pairing it with the process's own start,
captured once at spawn time, is what makes a later re-check trustworthy.

The start must not depend on the clock. macOS records it once, when the process
starts. Linux counts ticks since boot, and psutil adds the boot time to them,
which every clock step moves; here the boot id and the ticks name the process
instead, and the time only serves records that released versions read too.
"""

from __future__ import annotations

import asyncio
import os
import select
import signal
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import psutil

if sys.platform == "darwin":
    from psutil import _psosx


_PROC = Path("/proc")
# The start tick is field 22 of /proc/<pid>/stat; the fields after the command
# name, which may itself hold spaces and parentheses, begin with field 3.
_START_TICKS_AFTER_NAME = 22 - 3


@dataclass(frozen=True, eq=False)
class ProcessIdentity:
    """One process of one boot.

    ``start_ticks`` counts from the boot ``boot_id`` names; both are Linux's.
    Stored records have neither, so compare a stored identity with
    ``same_process``.
    """

    pid: int
    create_time: float
    boot_id: str | None = None
    start_ticks: int | None = None

    def _named_by(self) -> tuple[object, ...]:
        if self.start_ticks is None:
            return (self.pid, self.create_time)
        return (self.pid, self.boot_id, self.start_ticks)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ProcessIdentity):
            return NotImplemented
        return self._named_by() == other._named_by()

    def __hash__(self) -> int:
        return hash(self._named_by())

    def started_before(self, other: ProcessIdentity) -> bool:
        """Whether this process started first; both must be of one boot."""
        if self.start_ticks is not None and other.start_ticks is not None:
            return self.start_ticks < other.start_ticks
        return self.create_time < other.create_time


def same_process(recorded: ProcessIdentity, live: ProcessIdentity) -> bool | None:
    """Whether a recorded identity names ``live``; None when it cannot be told.

    Only a Linux record without start ticks can be undecided. Its time is the
    start in ticks plus the boot time in whole seconds, so a clock step shifts
    it by whole seconds and any other difference is another process.
    """
    if recorded == live:
        return True
    if recorded.pid != live.pid:
        return False
    if live.start_ticks is None or recorded.start_ticks is not None:
        return False
    shift = live.create_time - recorded.create_time
    if shift == 0:
        return True
    half_a_tick = 0.5 / _clock_ticks()
    return None if abs(shift - round(shift)) < half_a_tick else False


def _clock_ticks() -> int:
    return os.sysconf("SC_CLK_TCK")


def read_linux_identity(pid: int, *, proc: Path) -> ProcessIdentity:
    """Read one identity from ``proc``, a live or recorded /proc."""
    fields = (proc / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
    ticks = int(fields[_START_TICKS_AFTER_NAME])
    boot_time = next(
        float(line.split()[1])
        for line in (proc / "stat").read_bytes().splitlines()
        if line.startswith(b"btime ")
    )
    try:
        boot_id = (proc / "sys/kernel/random/boot_id").read_text("ascii").strip()
    except OSError:
        # Some containers hide it; the ticks still tell this boot's processes apart.
        boot_id = None
    return ProcessIdentity(
        pid=pid,
        create_time=ticks / _clock_ticks() + boot_time,
        boot_id=boot_id,
        start_ticks=ticks,
    )


def observe_process_identity(pid: int) -> ProcessIdentity:
    """Read a live process's identity, or raise as psutil does."""
    if sys.platform == "linux":
        try:
            return read_linux_identity(pid, proc=_PROC)
        except (FileNotFoundError, ProcessLookupError):
            raise psutil.NoSuchProcess(pid) from None
        except PermissionError:
            raise psutil.AccessDenied(pid) from None
    if sys.platform == "darwin":
        # psutil 7.2.2's native macOS value is the kernel's epoch birth
        # timestamp. Its public method additionally adjusts it for later
        # wall-clock changes, which cannot define a stable process identity.
        return ProcessIdentity(
            pid=pid, create_time=_psosx.Process(pid).create_time(monotonic=True)
        )
    return ProcessIdentity(pid=pid, create_time=psutil.Process(pid).create_time())


def capture_process_identity(pid: int) -> ProcessIdentity | None:
    """Snapshot a spawned process's identity immediately after it starts.

    Returns ``None`` if the pid is already gone or unreadable by the time
    this runs; a caller with no identity to compare against later must treat
    every re-check as inconclusive rather than as a confirmed exit.
    """
    try:
        return observe_process_identity(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def process_identity_still_alive(identity: ProcessIdentity) -> bool:
    """Whether the exact process this identity names is still running.

    ``False`` covers every way this is not the process it named: the pid no
    longer exists, the pid was reused (its process started at another time), or
    it is a zombie -- exited and awaiting reap, not "running" in the sense a
    caller asking this question means. An inconclusive read (``AccessDenied``,
    or an old record a clock step may have moved) is treated as still alive:
    this check gates a fallback that declares a process dead, and a false "still
    alive" only retains an unconfirmed resource, while a false "dead" would
    misreport a live process's outcome.
    """
    try:
        process = psutil.Process(identity.pid)
        if same_process(identity, observe_process_identity(identity.pid)) is False:
            return False
        if sys.platform == "darwin":
            # XNU detaches the task before publishing NOTE_EXIT, but changes
            # the BSD process status to SZOMB afterwards. A status-only read
            # can therefore call an already exited task live. A detached task
            # has no threads, independently of when its parent reaps it.
            if process.num_threads() == 0:
                return False
        return process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def process_identity_is_stopped(identity: ProcessIdentity) -> bool:
    """Whether a signal holds the exact process this identity names stopped."""
    try:
        process = psutil.Process(identity.pid)
        return (
            capture_process_identity(identity.pid) == identity
            and process.status() == psutil.STATUS_STOPPED
        )
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def kill_process_identity(identity: ProcessIdentity) -> None:
    """Kill the exact process this identity names, and no reused pid.

    One that is already exiting keeps its own exit status.
    """
    if capture_process_identity(identity.pid) != identity:
        return
    with suppress(ProcessLookupError):
        os.kill(identity.pid, signal.SIGKILL)


def end_recorded_process(identity: ProcessIdentity) -> bool:
    """End the recorded process; False when a live one may or may not be it."""
    try:
        process = psutil.Process(identity.pid)
        live = capture_process_identity(identity.pid)
        same = False if live is None else same_process(identity, live)
        if same is False or process.status() == psutil.STATUS_ZOMBIE:
            return True
        if same is None:
            return False
        process.kill()
        process.wait(timeout=5.0)
    except psutil.NoSuchProcess:
        pass
    return True


async def wait_for_process_identity_exit(identity: ProcessIdentity) -> None:
    """Join an acquired process identity through the kernel's exit event."""
    if not process_identity_still_alive(identity):
        return
    loop = asyncio.get_running_loop()
    exited: asyncio.Future[None] = loop.create_future()
    if sys.platform == "linux":
        try:
            descriptor = os.pidfd_open(identity.pid)
        except ProcessLookupError:
            return
        try:
            if not process_identity_still_alive(identity):
                return
            loop.add_reader(
                descriptor, lambda: exited.done() or exited.set_result(None)
            )
            try:
                await exited
            finally:
                loop.remove_reader(descriptor)
        finally:
            os.close(descriptor)
    elif sys.platform == "darwin":
        watch = select.kqueue()
        try:
            try:
                watch.control(
                    [
                        select.kevent(
                            identity.pid,
                            filter=select.KQ_FILTER_PROC,
                            flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                            fflags=select.KQ_NOTE_EXIT,
                        )
                    ],
                    0,
                    0,
                )
            except ProcessLookupError:
                return
            if not process_identity_still_alive(identity):
                return

            def observe_exit() -> None:
                if exited.done():
                    return
                for event in watch.control(None, 1, 0):
                    if event.flags & select.KQ_EV_ERROR:
                        exited.set_exception(OSError(event.data, "process exit watch"))
                        return
                    if (
                        event.ident == identity.pid
                        and event.filter == select.KQ_FILTER_PROC
                        and event.fflags & select.KQ_NOTE_EXIT
                    ):
                        exited.set_result(None)
                        return

            loop.add_reader(watch.fileno(), observe_exit)
            try:
                await exited
            finally:
                loop.remove_reader(watch.fileno())
        finally:
            watch.close()
    else:
        raise RuntimeError("process exit observation is unavailable on this platform")


__all__ = [
    "ProcessIdentity",
    "capture_process_identity",
    "kill_process_identity",
    "observe_process_identity",
    "process_identity_is_stopped",
    "process_identity_still_alive",
    "read_linux_identity",
    "same_process",
    "wait_for_process_identity_exit",
]
