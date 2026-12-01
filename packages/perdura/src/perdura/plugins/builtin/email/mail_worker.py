"""The one way a blocking mail client runs in a thread, and how it is stopped.

``imaplib`` and ``smtplib`` block. A cancellation -- the syscall guard's cancel
scope, a native Run cancel, a Step kill, a Context stop -- must not wait for a
socket read timeout, and must not leave a client the async side never received.
Two shapes carry that, because a connect and a command are not the same
problem:

- A **connect** owns fresh clients and shares nothing, so its worker thread is
  abandoned on cancellation and closes whatever it had built before returning.
  ``MailConnectAttempt`` is both the record of what was built and the way to
  close it from another thread, so a cancel lands at once instead of at the
  next read timeout, and a late result is closed rather than adopted.
- A **command** drives a client shared under a lock, so abandoning its thread
  would let two threads drive one ``imaplib`` client. ``run_mail_command``
  instead closes the socket the thread is blocked on, waits for the thread to
  end while the caller still holds the lock, and resets the client, which is
  left in an unknown protocol state by a cancelled command.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Coroutine
from contextvars import ContextVar, copy_context

import anyio
from anyio.from_thread import run as run_from_thread
from anyio.lowlevel import EventLoopToken, current_token
from loguru import logger
from perdura.primitive.text_redaction import sanitize_diagnostic_text

__all__ = [
    "MailConnectAttempt",
    "MailConnectCancelled",
    "finish_mail_cleanup",
    "run_mail_async",
    "run_mail_command",
]

_MAIL_LOOP = ContextVar[EventLoopToken]("email_worker_loop")


def run_mail_async[ResultT](
    operation: Callable[[], Coroutine[object, object, ResultT]],
) -> ResultT:
    return run_from_thread(operation, token=_MAIL_LOOP.get())


def finish_mail_cleanup(close: Callable[[], object], *, phase: str) -> None:
    """Attempt one external client's cleanup without replacing its primary fault."""
    try:
        close()
    except Exception as error:
        logger.warning(
            "[email] cleanup failed; phase={} exception_type={} reason={!r}",
            phase,
            type(error).__qualname__,
            sanitize_diagnostic_text(str(error)),
        )


class MailConnectCancelled(Exception):
    """The attempt this worker was building for is no longer wanted.

    Raised inside the worker thread, after it has closed what it built, so the
    late result of an abandoned connect never reaches the adapter.
    """


class MailConnectAttempt:
    """What one connect worker has built, and the one way to stop it.

    Shared between the thread that builds the clients and the async side that
    may abandon it, so every method is guarded. ``cancel`` is what makes a
    cancellation prompt: closing a carried socket ends the ``imaplib`` or
    ``smtplib`` call blocked on it immediately.
    """

    def __init__(self, *, deadline_seconds: float) -> None:
        if deadline_seconds <= 0.0:
            raise ValueError(
                "MailConnectAttempt: deadline_seconds must be positive; "
                f"deadline_seconds={deadline_seconds!r}"
            )
        self._lock = threading.Lock()
        self._cancelled = False
        self._closers: list[Callable[[], None]] = []
        self._deadline = time.monotonic() + deadline_seconds

    def remaining_seconds(self) -> float:
        """What is left of the connect deadline, never zero or negative.

        A client opened this late gets a read timeout no longer than the
        deadline it must finish inside; the scope around the worker is what
        actually ends the attempt.
        """

        return max(self._deadline - time.monotonic(), 0.001)

    def opened(self, close: Callable[[], None]) -> None:
        """Record one client this worker just built.

        A client opened after the attempt was cancelled is closed here and
        never returned, which is the case an abandoned thread would otherwise
        leak.
        """

        with self._lock:
            if not self._cancelled:
                self._closers.append(close)
                return
        finish_mail_cleanup(close, phase="cancelled late connect")
        raise MailConnectCancelled(
            "MailConnectAttempt.opened: this connect was cancelled while a "
            "client was being opened; the client was closed"
        )

    def checkpoint(self) -> None:
        """Stop the worker if the attempt was cancelled while it was blocked."""

        with self._lock:
            cancelled = self._cancelled
        if cancelled:
            self.close_everything_built()
            raise MailConnectCancelled(
                "MailConnectAttempt.checkpoint: this connect was cancelled"
            )

    def close_everything_built(self) -> None:
        """Close every client this worker opened, whatever it is doing now."""

        with self._lock:
            closers = tuple(self._closers)
            self._closers.clear()
        for close in closers:
            finish_mail_cleanup(close, phase="connect cancellation")

    def cancel(self) -> None:
        """Abandon the attempt: nothing built now or later survives it."""

        with self._lock:
            self._cancelled = True
        self.close_everything_built()

    def hand_over(self) -> None:
        """Give the built clients to the async side, if it still wants them.

        Called by the async owner after receiving the worker result, without
        yielding before publication. The worker keeps clients registered through
        its final checkpoint so cancellation cannot strand an unclaimed result.
        """

        with self._lock:
            if not self._cancelled:
                self._closers.clear()
                return
        self.close_everything_built()
        raise MailConnectCancelled(
            "MailConnectAttempt.hand_over: this connect was cancelled before "
            "its clients were handed over; they were closed"
        )


async def run_mail_command[ResultT](
    operation: Callable[[], ResultT],
    *,
    unblock: Callable[[], None],
    reset: Callable[[], None],
) -> ResultT:
    """Run one blocking mail call, cancelled by closing the socket it waits on.

    The caller still holds the client's lock while this waits for the thread to
    end, so no second thread ever drives the same client. A cancelled command
    leaves the protocol mid-exchange, so ``reset`` drops the client and the next
    call opens a fresh one.
    """

    context = copy_context()
    context.run(_MAIL_LOOP.set, current_token())
    worker = asyncio.get_running_loop().run_in_executor(None, context.run, operation)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        finish_mail_cleanup(unblock, phase="command cancellation unblock")
        with anyio.CancelScope(shield=True):
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                # The worker may itself be cancelled; the original cancellation
                # is re-raised after the client has been reset below.
                pass
            except Exception as error:
                logger.debug(
                    "[email] cancelled worker ended; exception_type={} reason={!r}",
                    type(error).__qualname__,
                    sanitize_diagnostic_text(str(error)),
                )
            finally:
                finish_mail_cleanup(reset, phase="cancelled command reset")
        raise
