"""Event-loop liveness watchdog.

A dedicated OS thread checks the event loop's monotonic heartbeat. When the
heartbeat stops advancing past a threshold, the watchdog captures current
thread stacks for Host diagnostics.

This is pure observation: it never cancels, restarts, or otherwise alters what
the loop executes.  ``faulthandler`` is also registered on SIGUSR1 so any
process can be asked for all thread stacks on demand.
"""

from __future__ import annotations

import asyncio
import faulthandler
import io
import math
import os
import signal
import sys
import threading
import time
from types import FrameType
from typing import TextIO

import anyio
from loguru import logger
from perdura.abi.runtime_diagnostics import (
    RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS,
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.config.host_environment import (
    PERDURA_LOOP_WATCHDOG_STALL_SECONDS_ENV,
)
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.context.loop_attribution import loop_work_context
from perdura.primitive.identities import ContextId
from perdura.primitive.text_redaction import sanitize_diagnostic_text

_DEFAULT_STALL_SECONDS = 5.0
_STACK_LOG_MAX_CHARS = 32_768
_STACK_MAX_THREADS = 128
_STACK_MAX_FRAMES = 64
_STACK_TRUNCATED = "\n[thread stacks truncated]"


def _bounded_stack_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - len(_STACK_TRUNCATED)] + _STACK_TRUNCATED


def _capture_thread_stacks(watched_thread_id: int) -> str:
    """Render live frames without loading source text or inspecting locals."""

    frames = sys._current_frames()
    watched_frame = frames.pop(watched_thread_id, None)
    stacks = [(watched_thread_id, watched_frame), *frames.items()]
    lines: list[str] = []
    for thread_id, top in stacks[:_STACK_MAX_THREADS]:
        role = " (watched loop)" if thread_id == watched_thread_id else ""
        lines.append(f"Thread {thread_id}{role}:")
        frame = top
        for _ in range(_STACK_MAX_FRAMES):
            if frame is None:
                break
            code = frame.f_code
            lines.append(
                f"  {code.co_filename[-512:]}:{frame.f_lineno} in {code.co_name[:128]}"
            )
            frame = frame.f_back
        if frame is not None:
            lines.append("  [remaining frames omitted]")
    if len(stacks) > _STACK_MAX_THREADS:
        lines.append("[remaining threads omitted]")
    return _bounded_stack_text(
        sanitize_diagnostic_text(
            _bounded_stack_text("\n".join(lines), _STACK_LOG_MAX_CHARS)
        ),
        _STACK_LOG_MAX_CHARS,
    )


def _fault_stream() -> TextIO | None:
    """The real stderr, or None when no dumpable file descriptor is available.

    faulthandler writes at the C level and needs a live fileno; the process
    stderr (``sys.__stderr__``, never the test/harness capture wrapper) is the
    stable target.  Returns None when even that has no descriptor so callers
    degrade gracefully instead of raising.
    """

    stream = sys.__stderr__
    if stream is None:
        return None
    try:
        stream.fileno()
    except (OSError, ValueError, io.UnsupportedOperation):
        return None
    return stream


def install_faulthandler() -> None:
    """Enable faulthandler and register SIGUSR1 to dump all thread stacks.

    Idempotent and best-effort: a no-op when stderr has no live descriptor.
    """

    stream = _fault_stream()
    if stream is None:
        return
    if not faulthandler.is_enabled():
        faulthandler.enable(file=stream)
    if hasattr(signal, "SIGUSR1"):
        faulthandler.register(signal.SIGUSR1, file=stream, all_threads=True, chain=True)


_TASK_DUMP_FALLBACK_SECONDS = 1.0


def dump_asyncio_tasks(loop: asyncio.AbstractEventLoop, stream: TextIO) -> None:
    """Write one coroutine-level stack block for every task on ``loop``.

    Thread-level dumps (faulthandler, the stall monitor above) cannot see
    coroutine frames, so a healthy-loop freeze — tasks parked forever in an
    await — is invisible to them.  This is the coroutine-level counterpart.
    Must run on the loop itself; pure observation, never mutates a task.
    """

    tasks = asyncio.all_tasks(loop)
    stream.write(f"[task_dump] {len(tasks)} asyncio tasks\n")
    for task in sorted(tasks, key=lambda item: item.get_name()):
        state = "done" if task.done() else "pending"
        stream.write(
            f"\n[task_dump] Task {task.get_name()!r} ({state}): {task.get_coro()!r}\n"
        )
        task.print_stack(file=stream)
    stream.flush()


def install_task_dump_signal(
    loop: asyncio.AbstractEventLoop,
    *,
    stream: TextIO | None = None,
) -> None:
    """Register SIGUSR2 to dump coroutine stacks of ``loop`` to stderr.

    The dump runs via ``call_soon_threadsafe`` because ``asyncio.all_tasks``
    and coroutine frames belong to the loop.  If the loop does not execute it
    within the fallback deadline, a one-line report says so — that case is the
    SIGUSR1/faulthandler (blocked-loop) domain.  No-op without a usable stderr
    descriptor or SIGUSR2 support, mirroring ``install_faulthandler``, and
    off the main thread (``signal.signal`` is main-thread-only; test harnesses
    run the server lifespan on a portal worker thread).
    """

    target = stream if stream is not None else _fault_stream()
    if target is None or not hasattr(signal, "SIGUSR2"):
        return
    if threading.current_thread() is not threading.main_thread():
        return

    def _handle(signum: int, frame: FrameType | None) -> None:
        del signum, frame
        executed = threading.Event()

        def _dump_on_loop() -> None:
            executed.set()
            dump_asyncio_tasks(loop, target)

        def _report_unresponsive() -> None:
            if executed.is_set():
                return
            target.write(
                "[task_dump] loop did not run the dump within "
                f"{_TASK_DUMP_FALLBACK_SECONDS}s; the loop itself is "
                "unresponsive - use SIGUSR1 for thread stacks\n"
            )
            target.flush()

        loop.call_soon_threadsafe(_dump_on_loop)
        fallback_timer = threading.Timer(
            _TASK_DUMP_FALLBACK_SECONDS, _report_unresponsive
        )
        fallback_timer.daemon = True
        fallback_timer.start()

    signal.signal(signal.SIGUSR2, _handle)


def _positive_seconds_from_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError(
            f"loop_watchdog: {name} must be a positive float; got {raw!r}"
        ) from error
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"loop_watchdog: {name} must be a finite positive float; got {value}"
        )
    return value


class LoopWatchdog:
    """One heartbeat (loop side) plus one monitor (thread side)."""

    def __init__(
        self,
        *,
        location: str,
        stall_seconds: float,
        diagnostic_sink: RuntimeDiagnosticSink | None = None,
    ) -> None:
        if not location.strip():
            raise ValueError("LoopWatchdog: location must be non-empty")
        if not math.isfinite(stall_seconds) or stall_seconds <= 0:
            raise ValueError(
                "LoopWatchdog: stall_seconds must be a finite positive float; "
                f"stall_seconds={stall_seconds}"
            )
        self._diagnostic_sink = diagnostic_sink
        self._location = location
        self._stall_seconds = stall_seconds
        self._heartbeat_seconds = stall_seconds / 2
        self._last_beat = time.monotonic()
        self._armed = False
        self._stopping = False
        self._generation = 0
        self._watched_thread_id = 0
        self._watched_loop: asyncio.AbstractEventLoop | None = None
        self._condition = threading.Condition()
        self._thread: threading.Thread | None = None

    @classmethod
    def from_environment(
        cls, *, location: str, diagnostic_sink: RuntimeDiagnosticSink | None = None
    ) -> LoopWatchdog:
        return cls(
            location=location,
            diagnostic_sink=diagnostic_sink,
            stall_seconds=_positive_seconds_from_env(
                PERDURA_LOOP_WATCHDOG_STALL_SECONDS_ENV, _DEFAULT_STALL_SECONDS
            ),
        )

    async def heartbeat(self) -> None:
        """Stamp the heartbeat on the watched loop until cancelled."""

        while True:
            if not self.beat():
                return
            await anyio.sleep(self._heartbeat_seconds)

    def beat(self) -> bool:
        """Publish one loop-progress notification and wake the observer."""

        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._condition:
            if self._stopping:
                return False
            self._last_beat = time.monotonic()
            self._watched_thread_id = threading.get_ident()
            self._watched_loop = loop
            self._armed = True
            self._generation += 1
            self._condition.notify_all()
        return True

    def start(self) -> None:
        with self._condition:
            if self._thread is not None:
                raise RuntimeError("LoopWatchdog.start: monitor already running")
            self._last_beat = time.monotonic()
            self._armed = False
            self._stopping = False
            self._generation = 0
            thread = threading.Thread(
                target=self._monitor, name="loop-watchdog", daemon=True
            )
            self._thread = thread
        thread.start()

    def stop(self) -> None:
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
            thread = self._thread
        if thread is None:
            return
        thread.join(timeout=self._stall_seconds + self._heartbeat_seconds)
        if thread.is_alive():
            raise RuntimeError(
                "LoopWatchdog.stop: monitor did not stop before its bounded join; "
                f"location={self._location} stall_seconds={self._stall_seconds}"
            )
        with self._condition:
            self._thread = None

    def _monitor(self) -> None:
        while True:
            with self._condition:
                while not self._stopping and not self._armed:
                    self._condition.wait()
                if self._stopping:
                    return
                observed_generation = self._generation
                observed_last_beat = self._last_beat
                deadline = observed_last_beat + self._stall_seconds
                remaining = max(0.0, deadline - time.monotonic())
                self._condition.wait(timeout=remaining)
                if self._stopping:
                    return
                observed_at = time.monotonic()
                generation_changed = self._generation != observed_generation
                watched_thread_id = self._watched_thread_id
                watched_loop = self._watched_loop

            if observed_at < deadline:
                continue
            lag_seconds = observed_at - observed_last_beat
            observer_delay_seconds = max(0.0, observed_at - deadline)
            if observer_delay_seconds >= self._heartbeat_seconds:
                context_id = (
                    None if generation_changed else _running_context(watched_loop)
                )
                self._log_observer_delay(
                    lag_seconds=lag_seconds,
                    observer_delay_seconds=observer_delay_seconds,
                    heartbeat_recovered=generation_changed,
                    context_id=context_id,
                )
                if not generation_changed:
                    self._log_recovery(
                        observed_last_beat,
                        self._wait_for_heartbeat(observed_generation),
                        context_id=context_id,
                    )
                continue
            if generation_changed:
                self._log_recovered_heartbeat(
                    lag_seconds=lag_seconds,
                    observer_delay_seconds=observer_delay_seconds,
                )
                continue
            context_id = _running_context(watched_loop)
            self._log_overdue_heartbeat(
                lag_seconds=lag_seconds,
                observer_delay_seconds=observer_delay_seconds,
                watched_thread_id=watched_thread_id,
                context_id=context_id,
            )
            self._log_recovery(
                observed_last_beat,
                self._wait_for_heartbeat(observed_generation),
                context_id=context_id,
            )

    def _wait_for_heartbeat(self, observed_generation: int) -> float | None:
        """When the loop next beat after `observed_generation`; None on stop."""

        with self._condition:
            while not self._stopping and self._generation == observed_generation:
                self._condition.wait()
            if self._generation == observed_generation:
                return None
            return self._last_beat

    def _log_recovery(
        self,
        stalled_since: float,
        recovered_at: float | None,
        *,
        context_id: ContextId | None,
    ) -> None:
        """State how long the loop went without a heartbeat, once it beat again.

        `stalled_seconds` spans the last heartbeat before the stall to the first
        one after it, so it bounds the stall from above by at most one
        heartbeat interval.
        """

        if recovered_at is None:
            return
        logger.warning(
            "[loop_watchdog] heartbeat recovered; location={} stalled_seconds={:.1f} "
            "threshold_seconds={:.1f}{}",
            self._location,
            recovered_at - stalled_since,
            self._stall_seconds,
            _context_field(context_id),
        )

    def _log_observer_delay(
        self,
        *,
        lag_seconds: float,
        observer_delay_seconds: float,
        heartbeat_recovered: bool,
        context_id: ContextId | None,
    ) -> None:
        logger.error(
            "[loop_watchdog] watchdog observer was delayed; "
            "location={} lag_seconds={:.1f} threshold_seconds={:.1f} "
            "observer_delay_seconds={:.1f} heartbeat_recovered={}{} "
            "historical thread stacks unavailable",
            self._location,
            lag_seconds,
            self._stall_seconds,
            observer_delay_seconds,
            heartbeat_recovered,
            _context_field(context_id),
        )

    def _log_recovered_heartbeat(
        self,
        *,
        lag_seconds: float,
        observer_delay_seconds: float,
    ) -> None:
        logger.error(
            "[loop_watchdog] heartbeat deadline missed but recovered; "
            "location={} lag_seconds={:.1f} threshold_seconds={:.1f} "
            "observer_delay_seconds={:.1f} heartbeat_recovered=True "
            "historical thread stacks unavailable",
            self._location,
            lag_seconds,
            self._stall_seconds,
            observer_delay_seconds,
        )

    def _log_overdue_heartbeat(
        self,
        *,
        lag_seconds: float,
        observer_delay_seconds: float,
        watched_thread_id: int,
        context_id: ContextId | None,
    ) -> None:
        stacks = _capture_thread_stacks(watched_thread_id)
        summary = (
            f"[loop_watchdog] heartbeat deadline missed; location={self._location} "
            f"lag_seconds={lag_seconds:.1f} threshold_seconds={self._stall_seconds:.1f} "
            f"observer_delay_seconds={observer_delay_seconds:.1f} "
            f"heartbeat_recovered=False{_context_field(context_id)}\n{stacks}"
        )
        logger.error("{}", summary)
        if self._diagnostic_sink is not None:
            self._diagnostic_sink.publish(
                RuntimeDiagnosticDraft(
                    severity=RuntimeDiagnosticSeverity.ERROR,
                    code=RuntimeDiagnosticCode.HOST_HEARTBEAT_OVERDUE,
                    occurred_at=time.time(),
                    summary=_bounded_stack_text(
                        summary, RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS
                    ),
                )
            )


def _running_context(loop: asyncio.AbstractEventLoop | None) -> ContextId | None:
    """The Context the task `loop` is running works for, when one is bound.

    Read from the watchdog thread: the loop's current task and that task's
    context variables are observed, never changed.
    """

    if loop is None:
        return None
    task = asyncio.current_task(loop)
    if task is None:
        return None
    return loop_work_context(task.get_context())


def _context_field(context_id: ContextId | None) -> str:
    return "" if context_id is None else f" context_id={context_id}"


__all__ = [
    "LoopWatchdog",
    "dump_asyncio_tasks",
    "install_faulthandler",
    "install_task_dump_signal",
]
