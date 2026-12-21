"""Raise a block's compute deadline into the block's own code.

The block's code runs on the main thread, on the loop that also reads the
Host's commands, so nothing outside the process can reach code that does not
yield. A real-time interval timer armed for the block's own deadline can: its
handler runs on the main thread at the instruction that thread was executing.

The handler raises only where the nearest frame that is not library code is
the Agent's. Anywhere else the stop is pending, and the runtime delivers it at
its own safe points: the line marker that precedes every statement of a block
body, and every call to the Host that is in flight.
"""

from __future__ import annotations

import asyncio
import signal
import threading
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path

import perdura
from perdura.abi.execution.sandbox import StepDeadlineExceeded
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext

# The file name every block of Agent code is compiled under.
AGENT_CODE_FILENAME = "<agent>"
# How often the stop is raised again in code that caught it and kept running.
STOP_TICK_SECONDS = 0.05

_RUNTIME_SOURCE_ROOTS = tuple(
    str(Path(entry).resolve()) + "/" for entry in perdura.__path__
)


class FrameOwner(StrEnum):
    AGENT = "agent"
    RUNTIME = "runtime"
    NOBODY = "nobody"


def nearest_frame_owner(
    frame: types.FrameType | None,
    *,
    ignored_filenames: tuple[str, ...] = (),
    agent_filename_prefix: str | tuple[str, ...] = AGENT_CODE_FILENAME,
) -> FrameOwner:
    """Who owns the nearest frame, outward from *frame*, that is not library code."""

    current = frame
    while current is not None:
        filename = current.f_code.co_filename
        if filename in ignored_filenames:
            current = current.f_back
            continue
        if filename.startswith(agent_filename_prefix):
            return FrameOwner.AGENT
        if filename.startswith(_RUNTIME_SOURCE_ROOTS):
            return FrameOwner.RUNTIME
        current = current.f_back
    return FrameOwner.NOBODY


def raise_pending_deadline_stop(ctx: SandboxProcessContext) -> None:
    """Deliver a pending stop at a statement boundary of the block's body."""

    if ctx.deadline_stop_armed and ctx.deadline_stop_pending:
        ctx.deadline_stop_pending = False
        raise StepDeadlineExceeded()


def _fail_calls_in_flight(ctx: SandboxProcessContext) -> None:
    """Raise the stop at every ``await`` of a call the Host has not answered."""

    if not ctx.deadline_stop_armed:
        return
    for pending in tuple(ctx.pending_syscalls.values()):
        if not pending.done():
            pending.set_exception(StepDeadlineExceeded())


def _timer_is_available() -> bool:
    return (
        hasattr(signal, "setitimer")
        and threading.current_thread() is threading.main_thread()
    )


@contextmanager
def armed_deadline_stop(ctx: SandboxProcessContext) -> Iterator[None]:
    """Stop the code run inside this scope when the block's deadline is reached."""

    deadline_at = ctx.current_deadline_at
    if deadline_at is None or not _timer_is_available():
        yield
        return
    loop = asyncio.get_running_loop()

    def _on_tick(signum: int, frame: types.FrameType | None) -> None:
        del signum
        if not ctx.deadline_stop_armed:
            return
        if nearest_frame_owner(frame) is FrameOwner.AGENT:
            ctx.deadline_stop_pending = False
            raise StepDeadlineExceeded()
        ctx.deadline_stop_pending = True
        loop.call_soon_threadsafe(_fail_calls_in_flight, ctx)

    previous_handler = signal.signal(signal.SIGALRM, _on_tick)
    ctx.deadline_stop_pending = False
    ctx.deadline_stop_armed = True
    armed_at = time.monotonic()
    previous_timer = signal.setitimer(
        signal.ITIMER_REAL,
        max(deadline_at - time.time(), STOP_TICK_SECONDS),
        STOP_TICK_SECONDS,
    )
    try:
        yield
    finally:
        # Cleared first: a tick between here and the disarm does nothing.
        ctx.deadline_stop_armed = False
        ctx.deadline_stop_pending = False
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        previous_remaining, previous_interval = previous_timer
        if previous_remaining > 0:
            previous_remaining = max(
                previous_remaining - (time.monotonic() - armed_at), 1e-6
            )
        signal.setitimer(signal.ITIMER_REAL, previous_remaining, previous_interval)


__all__ = [
    "AGENT_CODE_FILENAME",
    "STOP_TICK_SECONDS",
    "FrameOwner",
    "armed_deadline_stop",
    "nearest_frame_owner",
    "raise_pending_deadline_stop",
]
