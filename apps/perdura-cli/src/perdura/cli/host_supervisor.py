"""`perdura start`'s supervisor: one Host child, started again when it asks.

The supervisor is single-threaded and holds no Host state: it never opens the
Instance, starts a runtime service or launches a workload. It starts the Host child, waits
for it, and starts it again whenever a child that had become ready ended other
than by an ordinary stop: with the restart status, any other failing status,
or a signal. A child that ends with status 0 stopped ordinarily. A child that
ends before it became ready failed to start; a new process cannot fix that, so
its end is the end of supervision. The child says it is ready by writing one
byte to a pipe the supervisor hands it (``--host-ready-fd``). A stop asked of the supervisor
(SIGINT or SIGTERM) is passed to the child as SIGTERM and ends supervision
whatever the child then reports. The child shares
the supervisor's process group, so a terminal's Ctrl-C and a service manager's
group stop reach both; a terminal's SIGINT reaching the child as well as the
forwarded SIGTERM asks the Host for the same graceful stop twice.

The child's standard input is its lifeline: the Host stops when it reaches end
of file. A supervisor that was given a lifeline hands its own standard input
on, and the end of that input is a stop asked of the supervisor too: whatever
the child then reports, it is not started again. Otherwise it holds the write end of a fresh pipe, so a supervisor that
dies, even by SIGKILL, still stops its Host.
"""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic
from types import FrameType

from perdura.infra.runtime.host_restart import HOST_RESTART_EXIT_STATUS
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS

_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)
# Bytes on a lifeline are not a request; only its end of file is.
_LIFELINE_READ_BYTES = 4096
# On macOS a pipe with unread bytes may report POLLHUP only on the next
# poll. Keep the child's input intact and recheck only a handed-on lifeline.
_LIFELINE_RECHECK_MS = 250


class HostLaunch(StrEnum):
    """Which start of the supervised Host a child is."""

    INITIAL = "initial"
    RESTART = "restart"


class SupervisionEnd(StrEnum):
    """Why supervision ended."""

    HOST_STOPPED = "host_stopped"
    STARTUP_FAILED = "startup_failed"
    STOPPED = "stopped"
    RESTART_LOOP = "restart_loop"


@dataclass(frozen=True)
class HostRestartPolicy:
    """How quickly a Host that keeps ending is started again.

    A Host that ran at least ``quick_run_seconds`` before it ended starts again
    at once and clears the count. Each quicker end waits twice as long as
    the one before, from ``first_delay_seconds`` up to ``max_delay_seconds``,
    and the request after ``quick_restart_limit`` of them ends supervision.
    """

    quick_run_seconds: float = 300.0
    quick_restart_limit: int = 5
    first_delay_seconds: float = 1.0
    max_delay_seconds: float = 30.0

    def __post_init__(self) -> None:
        if self.quick_restart_limit < 0:
            raise ValueError("HostRestartPolicy: quick_restart_limit must be >= 0")
        if not 0 < self.first_delay_seconds <= self.max_delay_seconds:
            raise ValueError(
                "HostRestartPolicy: delays must satisfy 0 < first <= max; "
                f"first={self.first_delay_seconds!r} max={self.max_delay_seconds!r}"
            )

    def delay(self, quick_restarts: int) -> float:
        if quick_restarts == 0:
            return 0.0
        return min(
            self.first_delay_seconds * 2 ** (quick_restarts - 1),
            self.max_delay_seconds,
        )


DEFAULT_HOST_RESTART_POLICY = HostRestartPolicy()


@dataclass(frozen=True)
class SupervisedHost:
    """How supervision ended, with the last child's status and the restarts."""

    end: SupervisionEnd
    exit_status: int
    restarts: int


class _StopRequest:
    """The one stop asked of the supervisor, and the wake of its pauses."""

    def __init__(self, lifeline: int | None) -> None:
        self.requested = False
        self._deadline: float | None = None
        self.child: subprocess.Popen[bytes] | None = None
        self._lifeline = lifeline
        self._wake_read, self._wake_write = os.pipe()
        os.set_blocking(self._wake_read, False)
        os.set_blocking(self._wake_write, False)

    def handle(self, _signum: int, _frame: FrameType | None) -> None:
        if self.requested:
            return
        self._deadline = monotonic() + HOST_STOP_DEADLINE_SECONDS
        self.requested = True
        child = self.child
        if child is not None:
            child.send_signal(signal.SIGTERM)
        self._wake()

    def _wake(self, _signum: int = 0, _frame: FrameType | None = None) -> None:
        try:
            os.write(self._wake_write, b"\0")
        except BlockingIOError:
            return

    def wait_for_child(self, child: subprocess.Popen[bytes]) -> int:
        """Watch for stop requests without reading the child's standard input."""
        events = select.poll()
        events.register(self._wake_read, select.POLLIN)
        timeout = None
        if self._lifeline is not None:
            events.register(self._lifeline, select.POLLHUP)
            timeout = _LIFELINE_RECHECK_MS
        # Install before polling the child so an early exit cannot be missed.
        previous = signal.signal(signal.SIGCHLD, self._wake)
        try:
            while not self.requested:
                status = child.poll()
                if status is not None:
                    return status
                for fd, flags in events.poll(timeout):
                    if fd == self._wake_read:
                        os.read(fd, _LIFELINE_READ_BYTES)
                    elif flags & select.POLLHUP:
                        self.handle(signal.SIGTERM, None)
        finally:
            signal.signal(signal.SIGCHLD, previous)
            # An exit between the poll and the status read can leave a wake
            # byte behind. It must not shorten the next restart delay.
            try:
                os.read(self._wake_read, _LIFELINE_READ_BYTES)
            except BlockingIOError:
                pass

        deadline = self._deadline
        if deadline is None:
            raise RuntimeError("A running Host received a stop without a deadline.")
        try:
            return child.wait(timeout=max(0.0, deadline - monotonic()))
        except subprocess.TimeoutExpired:
            print("Host exceeded its shutdown deadline. Ending it.", file=sys.stderr)
            child.kill()
            return child.wait()

    def pause(self, seconds: float) -> bool:
        """Wait ``seconds`` unless a stop arrives; return whether one did.

        The end of the supervisor's own lifeline is such a stop, so a pause of
        no length still hears it.
        """

        deadline = monotonic() + seconds
        lifeline = [] if self._lifeline is None else [self._lifeline]
        while not self.requested:
            remaining = max(0.0, deadline - monotonic())
            ready, _, _ = select.select([self._wake_read, *lifeline], [], [], remaining)
            if not ready:
                break
            if any(
                fd in ready and not os.read(fd, _LIFELINE_READ_BYTES) for fd in lifeline
            ):
                self.requested = True
            elif self._wake_read in ready:
                break
        return self.requested

    def close(self) -> None:
        os.close(self._wake_read)
        os.close(self._wake_write)


def _exit_status(returncode: int) -> int:
    return 128 - returncode if returncode < 0 else returncode


@dataclass(frozen=True)
class _HostEnd:
    returncode: int
    ran_for: float
    ready: bool


def supervise_host(
    command: Callable[[HostLaunch, int], Sequence[str]],
    *,
    hand_on_stdin: bool,
    policy: HostRestartPolicy = DEFAULT_HOST_RESTART_POLICY,
    pause: Callable[[float], bool] | None = None,
    on_host_died: Callable[[int], None] | None = None,
) -> SupervisedHost:
    """Run the Host child ``command`` names until it stops ordinarily.

    ``command`` receives the launch and the descriptor the child writes one
    byte to once it is ready.
    ``pause`` waits before a restart and answers whether a stop arrived during
    it; the default waits on the supervisor's own stop signals.
    ``on_host_died`` hears the exit status of every end of a ready Host that
    it did not ask for itself (any failing status but the restart status, or
    a signal), before supervision decides whether to start it again.
    """

    stop = _StopRequest(sys.stdin.fileno() if hand_on_stdin else None)
    wait_before_restart = stop.pause if pause is None else pause
    previous = {sig: signal.signal(sig, stop.handle) for sig in _STOP_SIGNALS}
    try:
        launch = HostLaunch.INITIAL
        quick_restarts = 0
        restarts = 0
        while True:
            ended = _run_once(command, launch, stop, hand_on_stdin)
            returncode = ended.returncode
            if stop.pause(0):
                status = 0 if returncode == HOST_RESTART_EXIT_STATUS else returncode
                return SupervisedHost(
                    end=SupervisionEnd.STOPPED,
                    exit_status=_exit_status(status),
                    restarts=restarts,
                )
            if returncode == 0:
                return SupervisedHost(
                    end=SupervisionEnd.HOST_STOPPED, exit_status=0, restarts=restarts
                )
            if not ended.ready:
                return SupervisedHost(
                    end=SupervisionEnd.STARTUP_FAILED,
                    exit_status=_exit_status(returncode),
                    restarts=restarts,
                )
            if returncode != HOST_RESTART_EXIT_STATUS and on_host_died is not None:
                on_host_died(returncode)
            quick_restarts = (
                0 if ended.ran_for >= policy.quick_run_seconds else quick_restarts + 1
            )
            if quick_restarts > policy.quick_restart_limit:
                return SupervisedHost(
                    end=SupervisionEnd.RESTART_LOOP,
                    exit_status=_exit_status(returncode),
                    restarts=restarts,
                )
            if wait_before_restart(policy.delay(quick_restarts)):
                return SupervisedHost(
                    end=SupervisionEnd.STOPPED, exit_status=0, restarts=restarts
                )
            restarts += 1
            launch = HostLaunch.RESTART
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        stop.close()


def _run_once(
    command: Callable[[HostLaunch, int], Sequence[str]],
    launch: HostLaunch,
    stop: _StopRequest,
    hand_on_stdin: bool,
) -> _HostEnd:
    """Start one Host child, wait for its end, and say how it went."""

    lifeline_read, lifeline_write = (None, None) if hand_on_stdin else os.pipe()
    ready_read, ready_write = os.pipe()
    started_at = monotonic()
    try:
        child = subprocess.Popen(
            command(launch, ready_write),
            stdin=lifeline_read,
            pass_fds=(ready_write,),
        )
    except BaseException:
        os.close(ready_read)
        raise
    finally:
        os.close(ready_write)
        if lifeline_read is not None:
            os.close(lifeline_read)
    try:
        stop.child = child
        if stop.requested:
            child.send_signal(signal.SIGTERM)
        returncode = stop.wait_for_child(child)
    finally:
        stop.child = None
        if lifeline_write is not None:
            os.close(lifeline_write)
    try:
        os.set_blocking(ready_read, False)
        try:
            ready = os.read(ready_read, 1) != b""
        except BlockingIOError:
            # A descendant still holds the write end and nothing was written.
            ready = False
    finally:
        os.close(ready_read)
    return _HostEnd(
        returncode=returncode, ran_for=monotonic() - started_at, ready=ready
    )


__all__ = [
    "DEFAULT_HOST_RESTART_POLICY",
    "HostLaunch",
    "HostRestartPolicy",
    "SupervisedHost",
    "SupervisionEnd",
    "supervise_host",
]
