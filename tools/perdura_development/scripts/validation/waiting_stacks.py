"""Say where a test waits when its time limit ends the process.

pytest-timeout writes its stacks to the terminal, which a parallel worker does
not have, and it knows threads but not the asyncio tasks parked on a loop.
"""

from __future__ import annotations

import asyncio
import faulthandler
import gc
import os
import sys
import threading
import traceback
import types
from collections.abc import Iterator
from typing import TextIO

import pytest
import pytest_timeout

_LOG = pytest.StashKey[TextIO]()


def _awaited(link: object) -> object | None:
    """What one link of a chain of awaits waits for."""

    match link:
        case types.CoroutineType():
            return link.cr_await
        case types.AsyncGeneratorType():
            return link.ag_await
        case types.GeneratorType():
            return link.gi_yieldfrom
    # The step of an async generator keeps its generator to itself.
    return next(
        (
            held
            for held in gc.get_referents(link)
            if isinstance(held, types.AsyncGeneratorType)
        ),
        None,
    )


def _frames(coroutine: object) -> Iterator[tuple[types.FrameType, int]]:
    link: object | None = coroutine
    seen: set[int] = set()
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        frame = (
            getattr(link, "cr_frame", None)
            or getattr(link, "ag_frame", None)
            or getattr(link, "gi_frame", None)
        )
        if isinstance(frame, types.FrameType):
            yield frame, frame.f_lineno
        link = _awaited(link)


def write_waiting_stacks(stream: TextIO) -> None:
    """Write the stack of each thread, then the awaits of each pending task."""

    faulthandler.dump_traceback(file=stream, all_threads=True)
    loops = [
        held
        for held in gc.get_objects()
        if isinstance(held, asyncio.AbstractEventLoop) and held.is_running()
    ]
    for loop in loops:
        tasks = sorted(asyncio.all_tasks(loop), key=lambda task: task.get_name())
        stream.write(f"\n{len(tasks)} tasks wait on {loop!r}\n")
        for task in tasks:
            stack = traceback.StackSummary.extract(_frames(task.get_coro()))
            stream.write(f"\nTask {task.get_name()!r}\n{''.join(stack.format())}")
    stream.flush()


def pytest_configure(config: pytest.Config) -> None:
    # During a test, capture owns the process's stderr; here it does not yet.
    config.stash[_LOG] = os.fdopen(
        os.dup(sys.stderr.fileno()), "w", encoding="utf-8", errors="replace"
    )


def pytest_unconfigure(config: pytest.Config) -> None:
    log = config.stash.get(_LOG, None)
    if log is not None:
        del config.stash[_LOG]
        log.close()


def pytest_timeout_set_timer(
    item: pytest.Item, settings: pytest_timeout.Settings
) -> bool | None:
    """Write the stacks to the log of the run, then let pytest-timeout end it."""

    if settings.method != "thread":
        return None

    def expire() -> None:
        log = item.config.stash[_LOG]
        try:
            log.write(f"\nTimeout after {settings.timeout:g} s: {item.nodeid}\n")
            log.flush()
            write_waiting_stacks(log)
        finally:
            pytest_timeout.timeout_timer(item, settings)

    timer = threading.Timer(settings.timeout, expire)
    timer.name = f"timeout {item.nodeid}"

    def cancel() -> None:
        timer.cancel()
        timer.join()

    item.cancel_timeout = cancel  # ty: ignore[unresolved-attribute]
    timer.start()
    return True


__all__ = [
    "pytest_configure",
    "pytest_timeout_set_timer",
    "pytest_unconfigure",
    "write_waiting_stacks",
]
