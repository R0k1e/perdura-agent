"""What a killed Host was running has ended when the next Host opens.

The Host ends its processes when its broker dies, and the broker ends them when
the Host dies. When both are killed, only the record of the Instance is left.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import psutil
import pytest
from helpers.controlled_child_process import controlled_child_process
from helpers.conversation_runs import (
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.http_sdk_lane_app import open_lane_host
from helpers.process_command_lines import command_line
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from loguru import logger
from perdura.infra.persistence.instance.store_layout import (
    instance_process_mark_path,
)
from perdura.infra.process.process_broker import (
    ProcessBroker,
    ProcessRecord,
    ProcessSpawnError,
)
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    process_identity_still_alive,
)
from perdura.infra.process.process_session import end_recorded_session
from perdura.infra.process.protocol import ManagedProcessKind, ProcessStreamMode
from perdura.infra.runtime.shutdown_debt import (
    ShutdownDebtPublication,
    ShutdownDebtRecord,
    reclaim_shutdown_debt,
    shutdown_debt_path,
)

pytestmark = pytest.mark.anyio

_WRITES_ON = "while :; do echo on >> writes; sleep 0.05; done"
_RUN_IT = execute_python_turn(
    "Running it.",
    "session = await shell.new_session()\n"
    f"await session.spawn(['bash', '-c', {_WRITES_ON!r}])",
)


def _command_run_by(broker: psutil.Process, root: Path) -> list[ProcessIdentity]:
    """The command, and on Linux its sandbox, by their numbers outside of it."""

    running = [
        process
        for process in broker.children(recursive=True)
        if (command_line(process) or ("",))[-1] == _WRITES_ON
    ]
    assert any(process.name() == "bash" for process in running)
    recorded = ShutdownDebtRecord.model_validate_json(
        shutdown_debt_path(root).read_text()
    ).processes
    numbers = {
        process.pid for process in recorded if process_identity_still_alive(process)
    }
    for process in running:
        assert numbers & {process.pid, *(parent.pid for parent in process.parents())}
    identities = [capture_process_identity(process.pid) for process in running]
    return [identity for identity in identities if identity is not None]


def _host_whose_agent_runs_a_command(
    root: Path, connection: Connection, _cut: str
) -> None:
    async def run() -> None:
        with pytest.MonkeyPatch.context() as patch:
            async with (
                scripted_inference(root, patch, (_RUN_IT,)),
                open_lane_host(root) as host,
            ):
                context = await permitted_workspace_context(host)
                await post_directed_message(host, context, "Go")
                while not (written := list(root.glob("contexts/*/workspace/writes"))):
                    await anyio.sleep(0.02)
                (broker,) = (
                    process
                    for process in psutil.Process().children(recursive=True)
                    if any(
                        "perdura.infra.process.broker" in part
                        for part in command_line(process) or ()
                    )
                )
                command = ShutdownDebtRecord(
                    processes=tuple(_command_run_by(broker, root))
                )
                hold_host_at_cut(
                    connection,
                    json.dumps(
                        [broker.pid, str(written[0]), command.model_dump_json()]
                    ).encode(),
                )

    asyncio.run(run())


async def test_a_command_of_an_agent_ends_before_the_next_host_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def kill_broker(evidence: bytes) -> None:
        os.kill(json.loads(evidence)[0], signal.SIGKILL)

    root = tmp_path / "instance"
    evidence = await kill_host_at_cut(
        _host_whose_agent_runs_a_command, root, "", kill_first=kill_broker
    )
    _broker, written_to, running = json.loads(evidence)
    writes = Path(written_to)
    command = ShutdownDebtRecord.model_validate_json(running).processes
    assert command
    # On Linux bwrap ends the command as soon as its parent dies.
    if sys.platform == "darwin":
        assert all(map(process_identity_still_alive, command)), (
            "nothing was left for the next Host to end"
        )
        # What the command holds proves its Instance once its session has lost
        # its first process.
        held = {
            os.path.realpath(file.path)
            for process in command
            for file in psutil.Process(process.pid).open_files()
        }
        assert os.path.realpath(instance_process_mark_path(root)) in held
    try:
        async with (
            scripted_inference(root, monkeypatch, ("Seen.",) * 3) as inference,
            open_lane_host(root),
        ):
            assert not any(map(process_identity_still_alive, command))
            written = writes.read_text()
            await anyio.sleep(0.5)
            assert writes.read_text() == written
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not inference.received_payloads:
                    await anyio.sleep(0.05)
            told = json.dumps(inference.received_payloads[0])
            assert "The Host stopped while this CodeRun ran" in told
            assert "operation shell.spawn: outcome_unknown" in told
    finally:
        for process in filter(process_identity_still_alive, command):
            os.kill(process.pid, signal.SIGKILL)


def _record(
    root: Path, keep: Callable[[tuple[ProcessIdentity, ...]], None]
) -> ProcessRecord:
    mark = root / "mark"
    mark.touch()
    return ProcessRecord(keep=keep, mark=mark)


async def _run(broker: ProcessBroker, script: str) -> int:
    spawned = await broker.spawn(
        ("/bin/sh", "-c", script),
        process_kind=ManagedProcessKind.PROBE,
        cwd=None,
        env=subprocess_environment(),
        stdin=ProcessStreamMode.DEVNULL,
        stdout=ProcessStreamMode.DEVNULL,
        stderr=ProcessStreamMode.DEVNULL,
        new_session=True,
        inherited_descriptors=(),
    )
    await spawned.exited
    return spawned.pid


async def test_a_process_runs_only_after_it_is_recorded(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    recording, recorded = threading.Event(), threading.Event()
    records: list[tuple[int, ...]] = []

    def keep(processes: tuple[ProcessIdentity, ...]) -> None:
        recording.set()
        assert recorded.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        records.append(tuple(process.pid for process in processes))

    async with ProcessBroker.running(record=_record(tmp_path, keep)) as broker:
        started = asyncio.create_task(_run(broker, f"touch '{ran}'"))
        assert await asyncio.to_thread(
            recording.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert not ran.exists()
        recorded.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            pid = await started
            while records != [(pid,), ()]:
                await anyio.sleep(0.01)
        assert ran.exists()


async def test_a_process_that_cannot_be_recorded_does_not_run(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    disk_is_full = True

    def keep(_processes: tuple[ProcessIdentity, ...]) -> None:
        if disk_is_full:
            raise OSError("no space left")

    async with ProcessBroker.running(record=_record(tmp_path, keep)) as broker:
        with (
            anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            pytest.raises(ProcessSpawnError, match="no space left"),
        ):
            await _run(broker, f"touch '{ran}'")
        assert not ran.exists()
        disk_is_full = False
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await _run(broker, f"touch '{ran}'")
        assert ran.exists()


@dataclass(frozen=True)
class _Session:
    """A session whose first process has ended and whose other one runs on."""

    leader: ProcessIdentity
    left: ProcessIdentity
    daemon: ProcessIdentity


_LEAVES_TWO = """
import os, subprocess, sys
held = [int(sys.argv[1])]
waits = [sys.executable, "-c", "import time; time.sleep(600)"]
quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL}
left = subprocess.Popen(["nohup", *waits], pass_fds=held, **quiet)
daemon = subprocess.Popen(waits, pass_fds=held, start_new_session=True, **quiet)
print(left.pid, daemon.pid, flush=True)
sys.stdin.read()
"""


@asynccontextmanager
async def _session_without_its_leader(mark: Path) -> AsyncIterator[_Session]:
    mark.touch()
    with mark.open("rb") as held:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _LEAVES_TWO,
            str(held.fileno()),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            pass_fds=(held.fileno(),),
            env=subprocess_environment(),
            start_new_session=True,
        )
    assert process.stdin is not None
    assert process.stdout is not None
    leader = capture_process_identity(process.pid)
    left, daemon = map(
        capture_process_identity,
        map(int, (await process.stdout.readline()).split()),
    )
    assert leader is not None
    assert left is not None
    assert daemon is not None
    try:
        process.stdin.close()
        await process.wait()
        yield _Session(leader, left, daemon)
    finally:
        for started in (left, daemon):
            if process_identity_still_alive(started):
                os.kill(started.pid, signal.SIGKILL)


async def test_what_a_process_started_ends_although_the_process_has_ended(
    tmp_path: Path,
) -> None:
    mark = tmp_path / "mark"
    async with _session_without_its_leader(mark) as session:
        assert await asyncio.to_thread(end_recorded_session, session.leader, mark)
        assert not process_identity_still_alive(session.left)
        # It made a session of its own, which a clean stop leaves alone too.
        assert process_identity_still_alive(session.daemon)


async def test_a_reused_session_whose_leader_is_gone_is_left_alone(
    tmp_path: Path,
) -> None:
    """The record is a day old, so the session belongs to somebody else."""

    mark = tmp_path / "mark"
    mark.touch()
    async with _session_without_its_leader(tmp_path / "of-another") as session:
        day_old = replace(
            session.leader, create_time=session.leader.create_time - 86400
        )
        assert not await asyncio.to_thread(end_recorded_session, day_old, mark)
        assert process_identity_still_alive(session.left)


async def test_an_instance_ends_nothing_of_another_instance(tmp_path: Path) -> None:
    """Both records name the same number; only the Instance that started it may end it."""

    mine, other = tmp_path / "mine", tmp_path / "other"
    for root in (mine, other):
        instance_process_mark_path(root).parent.mkdir(parents=True)
        instance_process_mark_path(root).touch()
    async with _session_without_its_leader(
        instance_process_mark_path(other)
    ) as session:
        for root in (mine, other):
            assert ShutdownDebtPublication(root).publish(
                ShutdownDebtRecord(processes=(session.leader,))
            )
        warnings: list[str] = []
        sink = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            await reclaim_shutdown_debt(mine)
        finally:
            logger.remove(sink)
        assert process_identity_still_alive(session.left)
        assert shutdown_debt_path(mine).exists()
        assert any(
            "left alone" in warning and str(session.leader.pid) in warning
            for warning in warnings
        )

        await reclaim_shutdown_debt(other)
        assert not process_identity_still_alive(session.left)
        assert not shutdown_debt_path(other).exists()


async def test_a_record_from_before_a_restart_of_the_computer_ends_nothing(
    tmp_path: Path,
) -> None:
    """Its numbers belong to processes of the new start, or to none."""

    mark = tmp_path / "mark"
    mark.touch()
    async with controlled_child_process() as child:
        before = replace(
            child.identity,
            create_time=psutil.boot_time() - 60,
            start_ticks=None,
        )
        assert await asyncio.to_thread(end_recorded_session, before, mark)
        assert process_identity_still_alive(child.identity)
