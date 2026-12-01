from __future__ import annotations

import asyncio
import io
import os
import signal
import threading

import anyio
import pytest
from perdura.infra.diagnostics.loop_watchdog import (
    dump_asyncio_tasks,
    install_task_dump_signal,
)


@pytest.mark.anyio
async def test_dump_names_a_parked_coroutine_frame() -> None:
    output = io.StringIO()
    parked = anyio.Event()

    async def parked_forever() -> None:
        await parked.wait()

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(parked_forever)
        await anyio.sleep(0.01)
        dump_asyncio_tasks(asyncio.get_running_loop(), output)
        parked.set()

    text = output.getvalue()
    assert "asyncio tasks" in text
    assert "parked_forever" in text


@pytest.mark.anyio
async def test_quiet_loop_dump_lists_baseline_tasks_without_side_effects() -> None:
    output = io.StringIO()
    dump_asyncio_tasks(asyncio.get_running_loop(), output)
    assert "asyncio tasks" in output.getvalue()
    # The dump is observation only: the loop keeps running afterwards.
    await anyio.sleep(0)


@pytest.mark.anyio
async def test_sigusr2_schedules_a_dump_on_the_loop() -> None:
    output = io.StringIO()
    previous_handler = signal.getsignal(signal.SIGUSR2)
    install_task_dump_signal(asyncio.get_running_loop(), stream=output)
    try:
        os.kill(os.getpid(), signal.SIGUSR2)
        await anyio.sleep(0.05)
    finally:
        signal.signal(signal.SIGUSR2, previous_handler)
    assert "asyncio tasks" in output.getvalue()
    assert "test_sigusr2_schedules_a_dump_on_the_loop" in output.getvalue()


def test_install_is_a_noop_without_a_real_descriptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NoFileno:
        def fileno(self) -> int:
            raise OSError("no descriptor")

    previous_handler = signal.getsignal(signal.SIGUSR2)
    monkeypatch.setattr("sys.__stderr__", _NoFileno())
    install_task_dump_signal(asyncio.new_event_loop())
    assert signal.getsignal(signal.SIGUSR2) is previous_handler


def test_install_is_a_noop_off_the_main_thread() -> None:
    # Server lifespans run on a portal worker thread under test harnesses;
    # signal.signal there would raise and abort app startup.
    output = io.StringIO()
    previous_handler = signal.getsignal(signal.SIGUSR2)
    worker = threading.Thread(
        target=install_task_dump_signal,
        args=(asyncio.new_event_loop(),),
        kwargs={"stream": output},
    )
    worker.start()
    worker.join()
    assert signal.getsignal(signal.SIGUSR2) is previous_handler
