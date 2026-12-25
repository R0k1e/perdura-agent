"""Work measurements belong to the operation's execution context."""

import gc
from pathlib import Path
from threading import Condition, Event, Thread

import anyio
import pytest
from helpers.work_counters import count_path_calls, counting_executed_lines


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


class _CyclicGarbage:
    """An unreachable cycle whose finalizer is Python code."""

    def __init__(self, finalized: list[str]) -> None:
        self.itself = self
        self._finalized = finalized

    def __del__(self) -> None:
        self._finalized.append("finalized")


def test_a_collection_does_not_run_finalizers_inside_the_count() -> None:
    """A collection would add the finalizers of earlier garbage to the count.

    Whether one falls inside depends on what earlier tests allocated. The low
    threshold makes the allocations here always reach it.
    """

    finalized: list[str] = []
    during: list[str] = []

    def operation() -> None:
        _CyclicGarbage(finalized)
        kept = []
        for _ in range(5000):
            kept.append([])
        during.extend(finalized)

    thresholds = gc.get_threshold()
    gc.set_threshold(1)
    try:
        with counting_executed_lines():
            operation()
        assert gc.isenabled()
    finally:
        gc.set_threshold(*thresholds)

    assert during == []


@pytest.mark.anyio
async def test_path_calls_of_work_started_earlier_do_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested, finished = anyio.Event(), anyio.Event()

    async def other_reader() -> None:
        await requested.wait()
        tmp_path.stat()
        await anyio.to_thread.run_sync(tmp_path.stat)
        finished.set()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(other_reader)
        await anyio.wait_all_tasks_blocked()
        counted = count_path_calls(monkeypatch, "stat")
        requested.set()
        await finished.wait()
        unrelated = Thread(target=tmp_path.stat)
        unrelated.start()
        unrelated.join()
        assert counted.total() == 0

        tmp_path.stat()
        await anyio.to_thread.run_sync(tmp_path.stat)
        async with anyio.create_task_group() as started:
            started.start_soon(anyio.to_thread.run_sync, tmp_path.stat)
        assert counted.total() == 3
