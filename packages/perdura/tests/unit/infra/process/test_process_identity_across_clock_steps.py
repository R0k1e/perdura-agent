"""A process keeps its identity when the clock steps.

The Linux identity is read from recorded ``/proc`` contents, so every platform
the tests run on proves it. Linux keeps a process's start in ticks since boot
and moves the boot time in ``/proc/stat`` with each clock step.
"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest
from helpers.controlled_child_process import controlled_child_process
from perdura.infra.process import process_liveness
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    process_identity_still_alive,
    same_process,
)
from perdura.infra.runtime.host_restart import HostRestart, HostRestartReason
from perdura.infra.runtime.shutdown_debt import ShutdownDebtRecord

_PID = 4242
_TICKS = 8_412_377
_BOOT_TIME = 1_766_550_000
_BOOT = "3f1c6f0e-8a41-4a7e-9f0b-5a1f7f8f2d10"
_OTHER_BOOT = "b27a9c55-0d0c-4c39-8b1e-60c1a4c6e7aa"
# A command name may hold the characters that delimit it.
_STAT = (
    "{pid} (run (a) b) S 1 4242 4242 0 -1 4194560 2215 0 0 0 31 7 0 0 20 0 3 0 "
    "{ticks} 268435456 5120 18446744073709551615 1 1 0 0 0 0 0 16781312 134235650 "
    "0 0 0 17 5 0 0 0 0 0 0 0 0 0 0 0 0 0\n"
)


def _record_proc(
    proc: Path,
    *,
    pid: int = _PID,
    ticks: int = _TICKS,
    boot_time: int = _BOOT_TIME,
    boot_id: str | None = _BOOT,
) -> Path:
    (proc / str(pid)).mkdir(parents=True, exist_ok=True)
    (proc / str(pid) / "stat").write_text(_STAT.format(pid=pid, ticks=ticks))
    (proc / "stat").write_text(
        f"cpu  1 2 3 4\nintr 9\nctxt 8\nbtime {boot_time}\nprocesses 7\n"
    )
    random = proc / "sys/kernel/random"
    random.mkdir(parents=True, exist_ok=True)
    if boot_id is not None:
        (random / "boot_id").write_text(f"{boot_id}\n")
    return proc


def _observed(proc: Path, pid: int = _PID) -> ProcessIdentity:
    return process_liveness.read_linux_identity(pid, proc=proc)


def _as_an_older_version_wrote(identity: ProcessIdentity) -> ProcessIdentity:
    return ProcessIdentity(pid=identity.pid, create_time=identity.create_time)


@pytest.mark.parametrize("step", (-86_400, -1, 1, 3_600))
def test_a_clock_step_leaves_the_identity_unchanged(tmp_path: Path, step: int) -> None:
    before = _observed(_record_proc(tmp_path))
    after = _observed(_record_proc(tmp_path, boot_time=_BOOT_TIME + step))

    assert after.create_time == before.create_time + step
    assert after == before
    assert hash(after) == hash(before)
    assert same_process(before, after) is True


def test_another_boot_or_another_start_is_another_process(tmp_path: Path) -> None:
    recorded = _observed(_record_proc(tmp_path))

    reused = _observed(_record_proc(tmp_path, ticks=_TICKS + 1))
    rebooted = _observed(_record_proc(tmp_path, boot_id=_OTHER_BOOT))

    assert recorded not in {reused, rebooted}
    assert same_process(recorded, reused) is False
    assert same_process(recorded, rebooted) is False


def test_a_hidden_boot_id_still_ignores_the_clock(tmp_path: Path) -> None:
    before = _observed(_record_proc(tmp_path, boot_id=None))
    after = _observed(_record_proc(tmp_path, boot_id=None, boot_time=_BOOT_TIME - 90))

    assert before.boot_id is None
    assert same_process(before, after) is True


def test_an_older_record_is_undecided_only_after_whole_seconds(tmp_path: Path) -> None:
    live = _observed(_record_proc(tmp_path))
    recorded = _as_an_older_version_wrote(live)

    assert same_process(recorded, live) is True
    stepped = _observed(_record_proc(tmp_path, boot_time=_BOOT_TIME - 5))
    assert same_process(recorded, stepped) is None
    one_tick = 1 / os.sysconf("SC_CLK_TCK")
    reused = replace(recorded, create_time=recorded.create_time - 5 + one_tick)
    assert same_process(reused, live) is False


def test_the_order_of_starts_ignores_a_clock_step_between_them(tmp_path: Path) -> None:
    leader = _observed(_record_proc(tmp_path))
    member = _observed(
        _record_proc(tmp_path, pid=4300, ticks=_TICKS + 10, boot_time=_BOOT_TIME - 60),
        4300,
    )

    assert member.create_time < leader.create_time
    assert leader.started_before(member)
    assert not member.started_before(leader)


@pytest.mark.anyio
async def test_a_live_process_is_never_gone_after_a_clock_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with controlled_child_process() as child:
        pid = child.identity.pid
        monkeypatch.setattr(
            process_liveness,
            "observe_process_identity",
            lambda observed: _observed(tmp_path, observed),
        )
        current = _observed(_record_proc(tmp_path, pid=pid), pid)
        older = _as_an_older_version_wrote(current)
        _record_proc(tmp_path, pid=pid, boot_time=_BOOT_TIME + 7)

        assert process_identity_still_alive(current)
        assert process_identity_still_alive(older)
        assert not process_identity_still_alive(replace(current, start_ticks=1))


def test_a_stored_identity_keeps_the_form_released_versions_read(
    tmp_path: Path,
) -> None:
    """A rollback starts an earlier version, which refuses unknown fields."""

    current = _observed(_record_proc(tmp_path))
    released = {"pid": _PID, "create_time": 1766634123.77}

    record = ShutdownDebtRecord(processes=(current,))
    assert record.model_dump(mode="json")["processes"] == [released]
    restart = HostRestart(
        reason=HostRestartReason.HOST_ENDED,
        detail="fixture",
        requested_at=1.0,
        restarted_process=current,
    )
    assert restart.model_dump(mode="json")["restarted_process"] == released

    (stored,) = ShutdownDebtRecord.model_validate_json(
        record.model_dump_json()
    ).processes
    assert same_process(stored, current) is True
