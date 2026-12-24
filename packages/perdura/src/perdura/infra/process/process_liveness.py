"""Cross-platform "is this still the same live process" check.

Built on ``psutil`` (already a pinned dependency, already used by
``infra.diagnostics.runtime_stats``/``net_port``) rather than a hand-rolled
``/proc`` parser, so it works identically on the Linux and macOS hosts this
repository already supports. A raw pid is not a stable identity: the OS may
reuse it for an unrelated process. Pairing it with the process's own start
time, captured once at spawn time, is what makes a later re-check trustworthy.
"""

from __future__ import annotations

import asyncio
import os
import select
import signal
import sys
from contextlib import suppress
from dataclasses import dataclass

import psutil

if sys.platform == "darwin":
    from psutil import _psosx


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    create_time: float


def _process_birth_time(process: psutil.Process) -> float:
    if sys.platform == "darwin":
        # psutil 7.2.2's native macOS value is the kernel's epoch birth
        # timestamp. Its public method additionally adjusts it for later
        # wall-clock changes, which cannot define a stable process identity.
        return _psosx.Process(process.pid).create_time(monotonic=True)
    return process.create_time()


def capture_process_identity(pid: int) -> ProcessIdentity | None:
    """Snapshot a spawned process's identity immediately after it starts.

    Returns ``None`` if the pid is already gone or unreadable by the time
    this runs; a caller with no identity to compare against later must treat
    every re-check as inconclusive rather than as a confirmed exit.
    """
    try:
        process = psutil.Process(pid)
        return ProcessIdentity(pid=pid, create_time=_process_birth_time(process))
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def process_identity_still_alive(identity: ProcessIdentity) -> bool:
    """Whether the exact process this identity names is still running.

    ``False`` covers every way this is not the process it named: the pid no
    longer exists, the pid was reused (its current ``create_time`` no longer
    matches), or it is a zombie -- exited and awaiting reap, not "running" in
    the sense a caller asking this question means. An inconclusive read
    (``AccessDenied``) is treated as still alive: this check gates a
    fallback that declares a process dead, and a false "still alive" only
    retains an unconfirmed resource, while a false "dead" would misreport a
    live process's outcome.
    """
    try:
        process = psutil.Process(identity.pid)
        if _process_birth_time(process) != identity.create_time:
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
    "process_identity_is_stopped",
    "process_identity_still_alive",
    "wait_for_process_identity_exit",
]
