"""Shared anyio task-group failure normalization."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import anyio


@asynccontextmanager
async def unwrap_lone_task_group_failure() -> AsyncIterator[None]:
    """Re-raise a task group's single failure as itself, not as a group.

    A task group reports every failure as a `BaseExceptionGroup`, so a caller
    that opened structured children and hit one error sees a wrapper instead
    of the error itself -- and code that pattern-matches the original
    exception type (an owner-fault handler, a boundary mapper) stops
    recognizing it. Only a group carrying exactly one exception is unwrapped;
    a genuine multi-failure group is left intact, because there is no single
    exception it could honestly become.
    """

    try:
        yield
    except BaseExceptionGroup as group:
        failures: tuple[BaseException, ...] = group.exceptions
        while len(failures) == 1 and isinstance(failures[0], BaseExceptionGroup):
            failures = failures[0].exceptions
        if len(failures) != 1:
            raise
        raise failures[0] from None


async def run_both[First, Second](
    first: Callable[[], Awaitable[First]],
    second: Callable[[], Awaitable[Second]],
) -> tuple[First, Second]:
    """Await two independent operations concurrently and return both results.

    A failure of either cancels the other and is raised as itself.
    """

    first_results: list[First] = []

    async def run_first() -> None:
        first_results.append(await first())

    async with unwrap_lone_task_group_failure(), anyio.create_task_group() as group:
        group.start_soon(run_first)
        second_result = await second()
    (first_result,) = first_results
    return first_result, second_result


__all__ = ["run_both", "unwrap_lone_task_group_failure"]
