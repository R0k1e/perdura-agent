"""Measured ceilings for the one shared Host stop.

The ceilings cap time that is still left. They are not waits to add, and a
healthy stop is not delayed toward them. A deadline at or below the escalation
reserve keeps that whole deadline for the work in front of it, so a short test
budget is not reduced to zero.
"""

from __future__ import annotations

from perdura.kernel.operation.stop_clock import SharedStopClock

HOST_STOP_DEADLINE_SECONDS = 75.0
HOST_STOP_SIGNAL_CEILING_SECONDS = 1.0
HOST_STOP_HTTP_DRAIN_CEILING_SECONDS = 3.0
HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS = 65.0
HOST_STOP_ESCALATION_RESERVE_SECONDS = 5.0
HOST_STOP_ZMQ_CEILING_SECONDS = 2.0
HOST_STOP_BROKER_CEILING_SECONDS = 5.0
HOST_STOP_PROCESS_HOME_CEILING_SECONDS = 2.0
HOST_STOP_INTERPRETER_EXIT_CEILING_SECONDS = 2.0


def unwind_seconds(clock: SharedStopClock | None, fallback: float) -> float:
    """Seconds the next Context release may consume."""

    if clock is None:
        return fallback
    return max(0.0, clock.unwind_allowance(fallback))


__all__ = [
    "HOST_STOP_BROKER_CEILING_SECONDS",
    "HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS",
    "HOST_STOP_DEADLINE_SECONDS",
    "HOST_STOP_ESCALATION_RESERVE_SECONDS",
    "HOST_STOP_HTTP_DRAIN_CEILING_SECONDS",
    "HOST_STOP_INTERPRETER_EXIT_CEILING_SECONDS",
    "HOST_STOP_PROCESS_HOME_CEILING_SECONDS",
    "HOST_STOP_SIGNAL_CEILING_SECONDS",
    "HOST_STOP_ZMQ_CEILING_SECONDS",
    "unwind_seconds",
]
