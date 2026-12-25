"""Count the work an operation does, so a test can say how it scales.

A performance contract here is "the work of one operation is proportional to
X, not to how much history came before it". Wall-clock time cannot state that
without becoming a flaky budget, so these counters count work instead: Python
source lines and jumps executed (a loop over every retained record counts
once per record) and calls of one named filesystem method.
"""

from __future__ import annotations

import gc
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

import pytest


@dataclass
class ExecutedLineCount:
    lines: int = 0


# A `sys.monitoring` tool id no debugger, coverage tool, profiler or optimizer
# claims, so counting coexists with a coverage run of the same test.
_COUNTING_TOOL_ID = 4
_ACTIVE_COUNT: ContextVar[ExecutedLineCount | None] = ContextVar(
    "executed_line_count", default=None
)


@contextmanager
def counting_executed_lines() -> Iterator[ExecutedLineCount]:
    """Count every Python source line entered and every jump taken.

    A loop's backward jump counts once per iteration, even for a loop written
    on one line, so a scan over every retained record costs at least one
    count per record whether or not it calls a function. That is what makes
    this a measure of work rather than of calls.

    Automatic garbage collection is held off while counting. A collection runs
    the Python finalizers of whatever cycles earlier tests left behind, in the
    middle of the counted operation and as part of its count.
    """

    count = ExecutedLineCount()
    monitoring = sys.monitoring

    def _line(code: object, line_number: int) -> None:
        del code, line_number
        if _ACTIVE_COUNT.get() is count:
            count.lines += 1

    def _jump(code: object, instruction_offset: int, destination_offset: int) -> None:
        del code, instruction_offset, destination_offset
        if _ACTIVE_COUNT.get() is count:
            count.lines += 1

    monitoring.use_tool_id(_COUNTING_TOOL_ID, "perdura-work-counter")
    token = _ACTIVE_COUNT.set(count)
    collects_automatically = gc.isenabled()
    gc.disable()
    try:
        monitoring.register_callback(_COUNTING_TOOL_ID, monitoring.events.LINE, _line)
        monitoring.register_callback(_COUNTING_TOOL_ID, monitoring.events.JUMP, _jump)
        monitoring.set_events(
            _COUNTING_TOOL_ID, monitoring.events.LINE | monitoring.events.JUMP
        )
        try:
            yield count
        finally:
            monitoring.set_events(_COUNTING_TOOL_ID, monitoring.events.NO_EVENTS)
            monitoring.register_callback(
                _COUNTING_TOOL_ID, monitoring.events.LINE, None
            )
            monitoring.register_callback(
                _COUNTING_TOOL_ID, monitoring.events.JUMP, None
            )
    finally:
        monitoring.free_tool_id(_COUNTING_TOOL_ID)
        _ACTIVE_COUNT.reset(token)
        if collects_automatically:
            gc.enable()


def executed_lines(operation: Callable[[], object]) -> int:
    """Python source lines one synchronous operation executes."""

    with counting_executed_lines() as count:
        operation()
    return count.lines


async def async_executed_lines(operation: Callable[[], Awaitable[object]]) -> int:
    """Python source lines one awaited operation executes."""

    with counting_executed_lines() as count:
        await operation()
    return count.lines


@dataclass
class PathCallCounts:
    """Calls of each counted function or `pathlib.Path` method since the last reset."""

    counts: dict[str, int] = field(default_factory=dict)

    def reset(self) -> None:
        for name in self.counts:
            self.counts[name] = 0

    def total(self) -> int:
        return sum(self.counts.values())


def count_path_calls(monkeypatch: pytest.MonkeyPatch, *names: str) -> PathCallCounts:
    """Count calls of the named `Path` methods for the rest of the test."""

    recorded = PathCallCounts(counts=dict.fromkeys(names, 0))
    for name in names:
        original = getattr(Path, name)

        def _counting(
            self: Path,
            *args: object,
            _original: Callable[..., object] = original,
            _name: str = name,
            **kwargs: object,
        ) -> object:
            recorded.counts[_name] += 1
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(Path, name, _counting)
    return recorded


def count_os_calls(monkeypatch: pytest.MonkeyPatch, *names: str) -> PathCallCounts:
    """Count calls of the named `os` functions for the rest of the test."""

    recorded = PathCallCounts(counts=dict.fromkeys(names, 0))
    for name in names:
        original = getattr(os, name)

        def _counting(
            *args: object,
            _original: Callable[..., object] = original,
            _name: str = name,
            **kwargs: object,
        ) -> object:
            recorded.counts[_name] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(os, name, _counting)
    return recorded


__all__ = [
    "ExecutedLineCount",
    "PathCallCounts",
    "async_executed_lines",
    "count_os_calls",
    "count_path_calls",
    "counting_executed_lines",
    "executed_lines",
]
