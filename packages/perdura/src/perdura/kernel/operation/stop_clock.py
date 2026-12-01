"""The Host stop clock, as read by owners that cannot import the bootstrap."""

from __future__ import annotations

from typing import Protocol


class SharedStopClock(Protocol):
    """Remaining Context-unwind time on the one Host stop clock.

    Until a Host stop is requested, the caller's own deadline is returned and
    no shared phase starts. The first read after that request starts the
    unwind phase. Later reads return whatever part of that phase and of the
    Host deadline is still unused. Callers treat the result as a ceiling, not
    as a delay to insert.
    """

    def unwind_allowance(self, shutdown_deadline: float) -> float: ...


__all__ = ["SharedStopClock"]
