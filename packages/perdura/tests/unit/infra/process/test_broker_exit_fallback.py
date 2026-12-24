"""Broker requests expose primary and identity-based exit settlement."""

from __future__ import annotations

import asyncio
import base64
import os
import socket
import sys
from contextlib import asynccontextmanager

from helpers.held_loop_clock import held_loop_clock
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.process.broker_server import BrokerServer
from perdura.infra.process.process_liveness import (
    capture_process_identity,
    process_identity_still_alive,
)
from perdura.infra.process.protocol import (
    BROKER_RESPONSE_ADAPTER,
    BrokerProcessId,
    BrokerRequestId,
    ConfirmProcess,
    ManagedProcessKind,
    ProcessAcquired,
    ProcessExited,
    ProcessSpawned,
    ProcessStdin,
    ProcessStdinDrained,
    ProcessStreamMode,
    ReapSource,
    SpawnProcess,
)


class _Peer:
    def __init__(self, descriptor_socket):
        self.responses = asyncio.Queue()
        self.server = BrokerServer(self, descriptor_socket, (0, 1, 2))
        self.pid = None
        self.process_id = BrokerProcessId("owned-child")
        self.identity = None

    def write(self, data):
        self.responses.put_nowait(data)

    async def drain(self):
        pass

    async def response(self, response_type):
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                encoded = await self.responses.get()
                response = BROKER_RESPONSE_ADAPTER.validate_json(encoded)
                if isinstance(response, response_type):
                    return response

    async def start(self):
        await self.server.handle(
            SpawnProcess(
                request_id=BrokerRequestId("spawn"),
                process_id=self.process_id,
                process_kind=ManagedProcessKind.PROBE,
                argv=(sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"),
                cwd=None,
                environment=tuple(subprocess_environment().items()),
                stdin=ProcessStreamMode.PIPE,
                stdout=ProcessStreamMode.DEVNULL,
                stderr=ProcessStreamMode.DEVNULL,
                new_session=True,
                inherited_descriptors=(),
            )
        )
        acquired = await self.response(ProcessAcquired)
        self.pid = acquired.pid
        self.identity = capture_process_identity(acquired.pid)
        assert self.identity is not None
        await self.server.handle(ConfirmProcess(process_id=self.process_id))
        await self.response(ProcessSpawned)

    async def release(self):
        await self.server.handle(
            ProcessStdin(
                process_id=self.process_id,
                request_id=BrokerRequestId("release"),
                data=base64.b64encode(b"x").decode(),
                eof=True,
            )
        )
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while process_identity_still_alive(self.identity):
                await asyncio.sleep(0)


class _WithheldExitNotices:
    """asyncio's child watcher, keeping every notice until it is delivered."""

    def __init__(self, monkeypatch):
        self.notices = []
        for name in ("ThreadedChildWatcher", "PidfdChildWatcher"):
            monkeypatch.setattr(
                getattr(asyncio.unix_events, name),
                "add_child_handler",
                lambda _watcher, *notice: self.notices.append(notice),
            )

    def deliver(self):
        """Reap each child, as the watcher does, and pass its status on."""
        for pid, callback, *arguments in self.notices:
            _pid, status = os.waitpid(pid, 0)
            callback(pid, os.waitstatus_to_exitcode(status), *arguments)


@asynccontextmanager
async def _peer():
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as descriptor_socket:
        peer = _Peer(descriptor_socket)
        try:
            await peer.start()
            yield peer
        finally:
            await peer.server.close()


async def test_normal_exit_reports_os_wait():
    async with _peer() as peer:
        await peer.release()
        exited = await peer.response(ProcessExited)
        assert exited.returncode == 0
        assert exited.reap_source is ReapSource.OS_WAIT


async def test_close_confirms_a_spawned_process_and_is_repeatable():
    async with _peer() as peer:
        await asyncio.wait_for(
            peer.server.close(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert not process_identity_still_alive(peer.identity)
        await peer.server.close()


async def test_a_hung_primary_reap_does_not_delay_the_public_exit_event(monkeypatch):
    async with _peer() as peer:
        original_wait = asyncio.subprocess.Process.wait

        async def wait(process):
            if process.pid == peer.pid:
                await asyncio.Event().wait()
            return await original_wait(process)

        monkeypatch.setattr(asyncio.subprocess.Process, "wait", wait)
        await peer.release()
        exited = await peer.response(ProcessExited)
        assert exited.process_id == peer.process_id
        assert exited.returncode == 0
        assert exited.reap_source is ReapSource.OS_WAIT


async def test_still_alive_is_never_falsely_declared_dead():
    async with _peer() as peer:
        with held_loop_clock() as clock:
            clock.advance(90)
            for _ in range(10):
                await asyncio.sleep(0)
            assert process_identity_still_alive(peer.identity)
            assert peer.responses.empty()
        await peer.release()
        assert (await peer.response(ProcessExited)).returncode == 0


async def test_an_exit_whose_notice_is_withheld_still_reaches_the_owner(
    monkeypatch, capfd
):
    withheld = _WithheldExitNotices(monkeypatch)
    async with _peer() as peer:
        await peer.release()
        await peer.response(ProcessStdinDrained)
        try:
            with held_loop_clock() as clock:
                for _ in range(10):
                    await asyncio.sleep(0)
                assert peer.responses.empty()
                clock.advance(31)
                exited = await peer.response(ProcessExited)
        finally:
            withheld.deliver()
        assert exited.process_id == peer.process_id
        assert exited.returncode is None
        assert exited.reap_source is ReapSource.LIVENESS_FALLBACK
        await asyncio.sleep(0)
    reported = capfd.readouterr().err
    assert (
        f"no exit notice arrived but the process is confirmed gone; pid={peer.pid}"
        in reported
    )
    assert f"pid={peer.pid} returncode=0" in reported
