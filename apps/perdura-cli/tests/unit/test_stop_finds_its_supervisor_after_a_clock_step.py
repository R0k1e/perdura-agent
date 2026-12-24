"""`perdura stop` signals the supervisor that holds the lock, and no other."""

from __future__ import annotations

import asyncio
import json
import signal
from pathlib import Path

import pytest
from helpers.controlled_child_process import controlled_child_process
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.cli.composition import stop
from perdura.infra.process.process_liveness import ProcessIdentity
from perdura.infra.runtime.instance_lock import InstanceLock, InstanceLockHolder

_STARTED_AT = 1_766_634_123.77


def _linux_identity(pid: int, *, clock_step: float) -> ProcessIdentity:
    return ProcessIdentity(
        pid=pid,
        create_time=_STARTED_AT + clock_step,
        boot_id="3f1c6f0e-8a41-4a7e-9f0b-5a1f7f8f2d10",
        start_ticks=8_412_377,
    )


def _holder(pid: int, process: ProcessIdentity | None) -> InstanceLockHolder:
    return InstanceLockHolder(
        pid=pid,
        started_at=_STARTED_AT,
        runtime_id="cli-supervisor-fixture",
        process=process,
    )


@pytest.mark.anyio
async def test_a_clock_step_does_not_hide_the_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "instance.lock.supervisor"
    async with controlled_child_process() as child:
        pid = child.identity.pid
        monkeypatch.setattr(
            stop,
            "capture_process_identity",
            lambda observed: _linux_identity(observed, clock_step=-5.0),
        )
        holder = _holder(pid, _linux_identity(pid, clock_step=0.0))
        with InstanceLock(path=path, holder=holder):
            await stop.stop_supervisor(path, holder)
            returncode = await asyncio.wait_for(
                child.original_wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS
            )

    assert returncode == -signal.SIGTERM


@pytest.mark.anyio
async def test_an_undecided_older_supervisor_is_not_signalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "instance.lock.supervisor"
    async with controlled_child_process() as child:
        monkeypatch.setattr(
            stop,
            "capture_process_identity",
            lambda observed: _linux_identity(observed, clock_step=-5.0),
        )
        holder = _holder(child.identity.pid, None)
        with InstanceLock(path=path, holder=holder):
            # An older version refuses a holder with a field it does not know.
            assert "process" not in json.loads(path.read_text(encoding="utf-8"))
            with pytest.raises(RuntimeError, match="could not confirm"):
                await stop.stop_supervisor(path, holder)

        assert child.process.returncode is None
        assert await child.release() == 0
