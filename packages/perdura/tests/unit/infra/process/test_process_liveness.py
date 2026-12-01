from __future__ import annotations

import asyncio
import importlib
import os
import subprocess
import sys

import anyio
import psutil
import pytest
from helpers.controlled_child_process import controlled_child_process
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    process_identity_still_alive,
    wait_for_process_identity_exit,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


@pytest.mark.anyio
async def test_a_running_process_is_still_alive() -> None:
    async with controlled_child_process() as child:
        assert process_identity_still_alive(child.identity)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS adjusts epoch birth times")
@pytest.mark.anyio
async def test_a_wall_clock_adjustment_does_not_replace_a_live_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = importlib.import_module("psutil._psosx")
    async with controlled_child_process() as child:
        before = psutil.Process(child.identity.pid).create_time()
        original_adjustment = native.adjust_proc_create_time
        monkeypatch.setattr(
            native,
            "adjust_proc_create_time",
            lambda value: original_adjustment(value) + 120.0,
        )
        assert psutil.Process(child.identity.pid).create_time() == before + 120.0
        assert capture_process_identity(child.identity.pid) == child.identity
        assert process_identity_still_alive(child.identity)
        stale = ProcessIdentity(
            pid=child.identity.pid, create_time=child.identity.create_time - 1.0
        )
        assert not process_identity_still_alive(stale)
        await child.release()
        assert not process_identity_still_alive(child.identity)


@pytest.mark.anyio
async def test_an_exited_and_reaped_process_is_not_alive() -> None:
    async with controlled_child_process() as child:
        await child.release()
        assert not process_identity_still_alive(child.identity)


@pytest.mark.anyio
async def test_the_kernel_exit_observation_no_longer_reports_a_live_process() -> None:
    async with controlled_child_process() as child:
        started = asyncio.Event()

        async def observe() -> None:
            started.set()
            await wait_for_process_identity_exit(child.identity)
            assert not process_identity_still_alive(child.identity)

        observer = asyncio.create_task(observe())
        await started.wait()
        assert not observer.done()
        assert child.process.stdin is not None
        child.process.stdin.close()
        await asyncio.wait_for(observer, RUNTIME_OBSERVATION_BUDGET_SECONDS)


@pytest.mark.anyio
async def test_cancelling_an_exit_observation_preserves_the_live_process() -> None:
    async with controlled_child_process() as child:
        started = asyncio.Event()

        async def observe() -> None:
            started.set()
            await wait_for_process_identity_exit(child.identity)

        observer = asyncio.create_task(observe())
        await started.wait()
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer
        assert process_identity_still_alive(child.identity)
        await child.release()
        await wait_for_process_identity_exit(child.identity)


@pytest.mark.anyio
async def test_a_stale_create_time_reads_as_a_reused_pid_not_the_same_process() -> None:
    """A real pid-reuse race cannot be forced deterministically in a test.

    What a genuine reuse produces -- a live pid whose current create_time no
    longer matches what was captured at spawn -- is exercised directly here
    instead, since that mismatch is the only signal process_identity_still_alive
    has to detect reuse with.
    """
    async with controlled_child_process() as child:
        current = child.identity
        stale = ProcessIdentity(pid=current.pid, create_time=current.create_time - 1.0)
        assert not process_identity_still_alive(stale)
        assert process_identity_still_alive(current)


def test_a_nonexistent_pid_has_no_identity() -> None:
    # A pid this large is vanishingly unlikely to be live on any real host.
    assert capture_process_identity(2**30) is None


def test_a_nonexistent_pid_is_not_alive() -> None:
    identity = ProcessIdentity(pid=2**30, create_time=0.0)
    assert not process_identity_still_alive(identity)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The child shell waits on stdin through the read builtin so its process state can be observed; it installs nothing.",
)
@pytest.mark.skipif(
    sys.platform != "linux", reason="zombie reaping semantics are Linux-specific here"
)
@pytest.mark.anyio
async def test_a_zombie_process_is_not_alive() -> None:
    process = subprocess.Popen(
        ("/bin/sh", "-c", "printf 'ready\\n'; read -r marker"),
        env=subprocess_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        if process.stdout is None or process.stdin is None:
            raise RuntimeError("zombie fixture pipes were not opened")
        assert process.stdout.readline() == b"ready\n"
        identity = capture_process_identity(process.pid)
        assert identity is not None
        process.stdin.close()
        # Popen owns this child: no asyncio watcher can reap it before the
        # explicit wait below. A blocking WNOWAIT returns on the actual exit
        # and leaves it unreaped; the cap only bounds a child that never exits.
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await anyio.to_thread.run_sync(
                os.waitid,
                os.P_PID,
                process.pid,
                os.WEXITED | os.WNOWAIT,
                abandon_on_cancel=True,
            )
        assert psutil.Process(process.pid).status() == psutil.STATUS_ZOMBIE
        assert not process_identity_still_alive(identity)
    finally:
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        process.wait()
        if process.stdout is not None:
            process.stdout.close()
