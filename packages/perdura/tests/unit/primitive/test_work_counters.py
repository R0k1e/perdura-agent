"""Work measurements belong to the operation's execution context."""

from threading import Condition, Event, Thread

import anyio
import pytest
from helpers.work_counters import counting_executed_lines


def _noise(iterations: int) -> None:
    for _ in range(iterations):
        sum(range(10))


def _thread_work(iterations: int) -> int:
    requested = Event()
    completed = Condition()
    finished = False

    def background() -> None:
        nonlocal finished
        requested.wait()
        with completed:
            _noise(iterations)
            finished = True
            completed.notify()

    worker = Thread(target=background)
    worker.start()
    try:
        with completed, counting_executed_lines() as count:
            requested.set()
            completed.wait_for(lambda: finished)
        return count.lines
    finally:
        worker.join()


def test_work_count_excludes_another_thread() -> None:
    assert _thread_work(10) == _thread_work(10000)


async def _other_task_work(iterations: int) -> int:
    requested, finished = anyio.Event(), anyio.Event()

    async def background() -> None:
        await requested.wait()
        _noise(iterations)
        finished.set()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(background)
        with counting_executed_lines() as count:
            requested.set()
            await finished.wait()
    return count.lines


@pytest.mark.anyio
async def test_work_count_excludes_another_task() -> None:
    assert await _other_task_work(10) == await _other_task_work(10000)
