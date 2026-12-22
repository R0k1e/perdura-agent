"""Pause the effect clock while a person decides, without raising every timeout.

The syscall's wall deadline and the provider ceiling are one budget. Time spent
waiting for an authorization card is not provider work, so it does not consume
that budget and does not require a larger global timeout. The frozen
``LocalDeadline`` captured before the wait stays as it was; callers add
``effect_deadline_extension`` when they read it after the wait.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import anyio
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall_budget import (
    outside_the_syscall_ceiling_for_a_person,
)

EffectBarrier = Callable[[], Awaitable[None]]

_clock: ContextVar[EffectDeadlineClock | None] = ContextVar(
    "perdura_effect_deadline_clock", default=None
)
_scope: ContextVar[anyio.CancelScope | None] = ContextVar(
    "perdura_effect_deadline_scope", default=None
)
_barrier: ContextVar[EffectBarrier | None] = ContextVar(
    "perdura_effect_start_barrier", default=None
)


class EffectDeadlineClock:
    """One effect attempt's paused time, shared by the waiter and its budget."""

    def __init__(self, *, started_at: float, budget: float) -> None:
        if not math.isfinite(started_at) or not math.isfinite(budget) or budget < 0:
            raise ValueError(
                "EffectDeadlineClock requires a finite start and a "
                f"non-negative budget; started_at={started_at!r} budget={budget!r}"
            )
        self._started_at = started_at
        self._budget = budget
        self._paused_total = 0.0
        self._paused_at: float | None = None
        self._depth = 0

    def extension_seconds(self) -> float:
        """Time excluded from the original effect budget, including an open pause."""

        extra = self._paused_total
        if self._paused_at is not None:
            extra += anyio.current_time() - self._paused_at
        return extra

    def remaining_seconds(self) -> float:
        now = anyio.current_time()
        elapsed = now - self._started_at - self.extension_seconds()
        return self._budget - elapsed

    def pause(self) -> None:
        if self._depth == 0:
            self._paused_at = anyio.current_time()
            scope = _scope.get()
            if scope is not None:
                scope.deadline = math.inf
        self._depth += 1

    def resume(self) -> None:
        if self._depth == 0:
            raise RuntimeError("EffectDeadlineClock.resume without pause")
        self._depth -= 1
        if self._depth > 0 or self._paused_at is None:
            return
        now = anyio.current_time()
        self._paused_total += now - self._paused_at
        self._paused_at = None
        scope = _scope.get()
        if scope is None:
            return
        remaining = self.remaining_seconds()
        scope.deadline = now + max(0.0, remaining)


def effect_deadline_extension() -> float:
    """Seconds the current effect has spent waiting, or zero outside an effect."""

    clock = _clock.get()
    if clock is None:
        return 0.0
    return clock.extension_seconds()


def extend_local_deadline(deadline: LocalDeadline) -> LocalDeadline:
    """Return ``deadline`` plus any authorization wait already paused on it."""

    extension = effect_deadline_extension()
    if extension <= 0 or deadline.is_idle_only:
        return deadline
    return LocalDeadline(deadline.monotonic_at + extension)


@contextmanager
def bind_effect_deadline(budget: float) -> Iterator[None]:
    """Install the effect clock when this attempt does not already have one."""

    if _clock.get() is not None:
        yield
        return
    clock = EffectDeadlineClock(started_at=anyio.current_time(), budget=budget)
    token = _clock.set(clock)
    try:
        yield
    finally:
        _clock.reset(token)


@contextmanager
def bind_effect_deadline_scope(scope: anyio.CancelScope) -> Iterator[None]:
    """Let a pause disarm and restore this attempt's wall-clock scope."""

    token = _scope.set(scope)
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def pause_effect_deadline() -> Iterator[None]:
    """Stop the effect budget and the call's limit while it waits for a person."""

    with outside_the_syscall_ceiling_for_a_person():
        clock = _clock.get()
        if clock is None:
            yield
            return
        clock.pause()
        try:
            yield
        finally:
            clock.resume()


_step_stop_remaining: ContextVar[Callable[[], float] | None] = ContextVar(
    "perdura_step_stop_remaining", default=None
)


@contextmanager
def bind_step_stop_remaining(remaining_seconds: Callable[[], float]) -> Iterator[None]:
    """Name the seconds left before the Step that made this call is stopped.

    The effect budget above pauses for a person; the Step's compute deadline
    does not, because it bounds the code that is waiting on this call.
    """

    token = _step_stop_remaining.set(remaining_seconds)
    try:
        yield
    finally:
        _step_stop_remaining.reset(token)


def step_stop_remaining_seconds() -> float | None:
    """Seconds before the calling Step is stopped, or none outside a Step call."""

    remaining = _step_stop_remaining.get()
    return None if remaining is None else remaining()


def current_effect_barrier() -> EffectBarrier | None:
    return _barrier.get()


@contextmanager
def bind_effect_barrier(barrier: EffectBarrier) -> Iterator[None]:
    """Run ``barrier`` once, at provider entry, before the effect can start."""

    token = _barrier.set(barrier)
    try:
        yield
    finally:
        _barrier.reset(token)


__all__ = [
    "EffectBarrier",
    "EffectDeadlineClock",
    "bind_effect_barrier",
    "bind_effect_deadline",
    "bind_effect_deadline_scope",
    "bind_step_stop_remaining",
    "current_effect_barrier",
    "effect_deadline_extension",
    "extend_local_deadline",
    "pause_effect_deadline",
    "step_stop_remaining_seconds",
]
