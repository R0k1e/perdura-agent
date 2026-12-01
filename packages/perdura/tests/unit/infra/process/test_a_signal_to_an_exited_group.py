"""A signal to a process group that has already exited is answered, not raised.

Each exited state here is a real kernel state, never a faked errno. A leader
that exited but is not reaped leaves a group holding only a zombie, which
macOS answers with EPERM and Linux with success. A reaped leader leaves no
group, which both answer with ESRCH.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager

import psutil
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.process.process_group import signal_group_or_leader


@contextmanager
def _exited_session_leader() -> Iterator[subprocess.Popen[bytes]]:
    """A child that led its own session and has exited but is not yet reaped."""
    child = subprocess.Popen(
        ("/bin/sh", "-c", "exit 0"),
        env=subprocess_environment(),
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + RUNTIME_OBSERVATION_BUDGET_SECONDS
        while psutil.Process(child.pid).status() != psutil.STATUS_ZOMBIE:
            assert time.monotonic() < deadline, "the child never exited"
            time.sleep(0.01)
        yield child
    finally:
        child.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)


def test_a_group_of_only_an_exited_leader_is_answered_as_exited() -> None:
    with _exited_session_leader() as leader:
        signal_group_or_leader(leader.pid, leader.pid, signal.SIGTERM)

        assert leader.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS) == 0


def test_a_group_whose_leader_was_reaped_is_answered_as_exited() -> None:
    with _exited_session_leader() as leader:
        leader.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)

        signal_group_or_leader(leader.pid, leader.pid, signal.SIGKILL)


def test_a_live_process_the_caller_may_not_signal_is_reported() -> None:
    init_owner = psutil.Process(1).uids().real
    assert init_owner != os.getuid(), "this check needs pid 1 owned by another user"

    absent_group = 2**30
    assert not psutil.pid_exists(absent_group)
    with pytest.raises(PermissionError):
        signal_group_or_leader(absent_group, 1, 0)


@pytest.mark.anyio
async def test_a_broker_that_exits_as_its_shutdown_grace_runs_out_still_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_wait = asyncio.subprocess.Process.wait
    broker_pid = None
    calls = 0

    async def wait(process):
        nonlocal calls
        returncode = await real_wait(process)
        if process.pid == broker_pid:
            calls += 1
            if calls == 1:
                raise TimeoutError
        return returncode

    monkeypatch.setattr(asyncio.subprocess.Process, "wait", wait)
    async with ProcessBroker.running() as broker:
        broker_pid = broker.pid
    assert calls >= 1
    with pytest.raises(psutil.NoSuchProcess):
        psutil.Process(broker_pid).status()
