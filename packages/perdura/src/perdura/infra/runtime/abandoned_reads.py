"""Reads whose caller may stop waiting while their thread goes on.

Each read has a connection to itself while it runs, so a thread left behind
keeps nobody else waiting and releases everything once its store answers.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass

from anyio import get_cancelled_exc_class, to_thread
from perdura.primitive.identities import ContextId

_LEFT_AT_ONCE = 16


@dataclass(eq=False)
class _Read:
    context_id: ContextId
    started: bool = False
    ended: bool = False
    dropped: bool = False


class AbandonedReads:
    """Runs reads in threads and bounds how many of them are left behind."""

    def __init__(self, limit: int = _LEFT_AT_ONCE) -> None:
        self._limit = limit
        # Threads end after their caller, and after its event loop.
        self._lock = threading.Lock()
        self._left: set[_Read] = set()

    async def run[AnswerT](
        self, context_id: ContextId, answer: Callable[[], AnswerT]
    ) -> AnswerT:
        """Answer in a thread that a cancelled caller leaves behind.

        TimeoutError while an earlier read of this Context is still left, or
        while as many as may be are: its store does not answer either, and
        another thread would wait on it as well.
        """

        read = _Read(context_id)
        with self._lock:
            if len(self._left) >= self._limit or any(
                left.context_id == context_id for left in self._left
            ):
                raise TimeoutError(
                    f"An earlier read of this Context has not ended: {context_id}"
                )

        def run_here() -> AnswerT:
            with self._lock:
                if read.dropped:
                    raise TimeoutError("Nobody waits for this read any more")
                read.started = True
            try:
                return answer()
            finally:
                with self._lock:
                    read.ended = True
                    self._left.discard(read)

        try:
            return await to_thread.run_sync(run_here, abandon_on_cancel=True)
        except get_cancelled_exc_class():
            with self._lock:
                if not read.started:
                    read.dropped = True
                elif not read.ended:
                    self._left.add(read)
            raise


__all__ = ["AbandonedReads"]
