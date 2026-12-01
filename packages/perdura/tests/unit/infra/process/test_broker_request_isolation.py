"""One failed request about one managed process never ends the broker.

The group-signal case drives `BrokerServer` in-process so the interleaving that
macOS answers with EPERM is held open on purpose: the child has exited, asyncio
has not reaped it yet, and the group it led holds nothing but that zombie. The
stdin case goes through the real broker, because nothing there is a race.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import anyio
import psutil
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.process.broker_server import BrokerServer
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.process.protocol import (
    BROKER_RESPONSE_ADAPTER,
    BrokerProcessId,
    BrokerRequestId,
    ConfirmProcess,
    ManagedProcessKind,
    ProcessAcquired,
    ProcessExited,
    ProcessSpawned,
    ProcessStreamMode,
    SignalProcess,
    SpawnProcess,
)


class _RecordingWriter:
    def __init__(self) -> None:
        self.lines: list[bytes] = []
        self.spawned = asyncio.Event()
        self.exited = asyncio.Event()

    def write(self, data: bytes) -> None:
        self.lines.append(data)
        response = BROKER_RESPONSE_ADAPTER.validate_json(data)
        if isinstance(response, ProcessSpawned):
            self.spawned.set()
        if isinstance(response, ProcessExited):
            self.exited.set()

    async def drain(self) -> None:
        return None


def _server(*, stdin: int = 0) -> tuple[BrokerServer, _RecordingWriter]:
    writer = _RecordingWriter()
    server = BrokerServer(
        writer=writer,  # type: ignore[arg-type]
        descriptor_socket=socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM),
        inherited_standard_streams=(stdin, 1, 2),
    )
    return server, writer


@contextmanager
def _reaping_held(monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
    """Keep asyncio's child watcher from reaping until the event is set.

    The non-Linux threaded watcher may reap concurrently with the test.
    Linux's pidfd watcher runs on the event-loop thread; the test instead keeps
    that thread in the synchronous release/observe/signal interleaving below.
    """

    release = threading.Event()
    real_waitpid = os.waitpid

    def held_waitpid(pid: int, options: int) -> tuple[int, int]:
        if options == 0:
            release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return real_waitpid(pid, options)

    if sys.platform != "linux":
        monkeypatch.setattr(os, "waitpid", held_waitpid)
    try:
        yield release
    finally:
        release.set()


async def _until_zombie(pid: int) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
            await anyio.sleep(0.01)


def _exits(writer: _RecordingWriter) -> list[ProcessExited]:
    return [
        response
        for response in (
            BROKER_RESPONSE_ADAPTER.validate_json(line) for line in writer.lines
        )
        if isinstance(response, ProcessExited)
    ]


@pytest.mark.anyio
async def test_a_group_signal_to_a_group_of_only_a_zombie_leaves_the_broker_serving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control_read, control_write = os.pipe()
    server, writer = _server(stdin=control_read)
    process_id = BrokerProcessId("zombie-group")
    try:
        with _reaping_held(monkeypatch) as release:
            await server.handle(
                SpawnProcess(
                    request_id=BrokerRequestId("spawn"),
                    process_id=process_id,
                    process_kind=ManagedProcessKind.PROBE,
                    argv=(sys.executable, "-c", "import os; os.read(0, 1)"),
                    cwd=None,
                    environment=tuple(sorted(subprocess_environment().items())),
                    stdin=ProcessStreamMode.INHERIT,
                    stdout=ProcessStreamMode.DEVNULL,
                    stderr=ProcessStreamMode.DEVNULL,
                    new_session=True,
                    inherited_descriptors=(),
                )
            )
            acquired = BROKER_RESPONSE_ADAPTER.validate_json(writer.lines[0])
            assert isinstance(acquired, ProcessAcquired), acquired
            await server.handle(ConfirmProcess(process_id=process_id))
            await writer.spawned.wait()
            pid = acquired.pid
            # The signal lands after the child has exited but before it is reaped,
            # while the group recorded at spawn holds only that zombie. That is the
            # interleaving the broker once died of.
            os.write(control_write, b"x")
            if sys.platform == "linux":
                observed = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
                assert observed is not None
                assert observed.si_code == os.CLD_EXITED
                assert observed.si_status == 0
                assert psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
                # No asynchronous checkpoint occurs from release until _signal:
                # handle(SignalProcess) takes its synchronous request branch. Thus
                # Linux's pidfd callback cannot reap the observed child first.
            else:
                await _until_zombie(pid)

            still_serving = await server.handle(
                SignalProcess(
                    process_id=process_id,
                    signal_number=signal.SIGTERM,
                    process_group=True,
                )
            )
            release.set()

            assert still_serving is True
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await writer.exited.wait()
    finally:
        os.close(control_write)
        os.close(control_read)
        await server.close()

    assert [exited.returncode for exited in _exits(writer)] == [0]


_CLOSES_ITS_STDIN = (
    "import os, time; os.close(0); print('closed', flush=True); time.sleep(60)"
)


@pytest.mark.anyio
async def test_a_stdin_write_to_a_closed_pipe_leaves_the_broker_serving() -> None:
    async with ProcessBroker.running() as broker:
        reader = await broker.spawn(
            (sys.executable, "-c", _CLOSES_ITS_STDIN),
            process_kind=ManagedProcessKind.PROBE,
            cwd=None,
            env=subprocess_environment(),
            stdin=ProcessStreamMode.PIPE,
            stdout=ProcessStreamMode.PIPE,
            stderr=ProcessStreamMode.DEVNULL,
            new_session=True,
            inherited_descriptors=(),
        )
        assert reader.stdout is not None
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            assert await reader.stdout.readline() == b"closed\n"

        with pytest.raises(BrokenPipeError):
            await broker.write_stdin(reader.process_id, b"x" * 65536, eof=False)
        after = await broker.spawn(
            ("/bin/sh", "-c", "exit 0"),
            process_kind=ManagedProcessKind.PROBE,
            cwd=None,
            env=subprocess_environment(),
            stdin=ProcessStreamMode.DEVNULL,
            stdout=ProcessStreamMode.DEVNULL,
            stderr=ProcessStreamMode.DEVNULL,
            new_session=True,
            inherited_descriptors=(),
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            outcome = await asyncio.shield(after.exited)
        broker.signal_nowait(reader.process_id, signal.SIGKILL, process_group=True)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await asyncio.shield(reader.exited)

    assert outcome.returncode == 0
