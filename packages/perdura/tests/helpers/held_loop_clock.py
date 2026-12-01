"""A loop clock that moves only when the test moves it.

asyncio arms every timer -- ``sleep``, ``wait_for``, anyio's ``move_on_after``
and ``fail_after`` -- against ``loop.time()``. While this clock is held no
armed timer comes due, so work that settles did so through an event, never
through elapsed time. A held run is bounded by scheduler turns instead of
seconds, which host load cannot stretch or shrink.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from typing import Final

import pytest

# Far more turns than any event-driven settlement in these tests takes, and no
# number of turns brings a held timer due.
SETTLEMENT_TURNS: Final = 10_000


class HeldLoopClock:
    """The running loop's time, advanced only by ``advance``."""

    def __init__(self, now: float) -> None:
        self._now = now

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError(f"a held loop clock only moves forward; seconds={seconds}")
        self._now += seconds


@contextmanager
def held_loop_clock() -> Iterator[HeldLoopClock]:
    """Hold the running loop's clock for the body of this block."""

    loop = asyncio.get_running_loop()
    clock = HeldLoopClock(loop.time())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(loop, "time", clock)
        yield clock


async def settle_without_elapsed_time[T](
    operation: Coroutine[object, object, T], *, turns: int = SETTLEMENT_TURNS
) -> T:
    """Run ``operation`` on a held clock and return its result or raise its error.

    The operation shares this task's context. When it has not settled within
    ``turns`` scheduler turns it was waiting on time rather than on an event:
    the clock is released, the operation cancelled, and the run fails.
    """

    with held_loop_clock():
        task = asyncio.create_task(operation)
        for _ in range(turns):
            if task.done():
                return task.result()
            await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    raise AssertionError(
        "operation did not settle without elapsed time; "
        f"turns={turns} expected=an event, not a timer, to end it"
    )


__all__ = [
    "SETTLEMENT_TURNS",
    "HeldLoopClock",
    "held_loop_clock",
    "settle_without_elapsed_time",
]
