"""The one connection between the Host and a sandbox process."""

from __future__ import annotations

import asyncio
import json
import socket
import struct
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.runtime.sandbox.bootstrap_view import bootstrap_view_channel
from perdura.infra.runtime.sandbox.isolated_bootstrap import VIEW_EXPORT_ACK
from perdura.infra.runtime.sandbox.sandbox_channel import (
    SandboxChannel,
    SandboxChannelClosed,
    SandboxChannelProtocolError,
    SandboxChannelWriter,
    encode_frame,
    read_frame,
)


class _Pair:
    """A Host channel and the raw endpoint a sandbox would have inherited."""

    def __init__(self, sandbox: socket.socket) -> None:
        self.sandbox = sandbox
        self.received: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.ended = asyncio.Event()
        self.host: SandboxChannel
        self._writers: list[asyncio.StreamWriter] = []

    async def reader(self) -> asyncio.StreamReader:
        """Read as the sandbox does; a dropped writer would close its stream."""

        reader, writer = await asyncio.open_unix_connection(sock=self.sandbox.dup())
        self._writers.append(writer)
        return reader

    def close(self) -> None:
        self.host.close()
        for writer in self._writers:
            writer.close()
        self.sandbox.close()


@asynccontextmanager
async def _pair() -> AsyncIterator[_Pair]:
    host, sandbox = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    pair = _Pair(sandbox)
    pair.host = await SandboxChannel.open(
        host, on_message=pair.received.put_nowait, on_end=pair.ended.set
    )
    try:
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            yield pair
    finally:
        pair.close()


@pytest.mark.asyncio
async def test_a_large_message_crosses_whole_in_both_directions() -> None:
    body = "x" * (32 * 1024 * 1024)
    async with _pair() as pair:
        writer = SandboxChannelWriter(pair.sandbox)
        reader = await pair.reader()

        writer.put(json.dumps({"type": "reply", "body": body}).encode())
        pair.host.send({"type": "command", "body": body})

        assert await pair.received.get() == {"type": "reply", "body": body}
        payload = await read_frame(reader)
        assert payload is not None
        assert json.loads(payload) == {"type": "command", "body": body}
        writer.close(RUNTIME_OBSERVATION_BUDGET_SECONDS)


@pytest.mark.asyncio
async def test_messages_arrive_in_order_however_the_stream_is_cut() -> None:
    frames = b"".join(
        encode_frame(json.dumps({"type": "reply", "n": n}).encode()) for n in range(20)
    )
    async with _pair() as pair:
        loop = asyncio.get_running_loop()
        pair.sandbox.setblocking(False)
        for start in range(0, len(frames), 7):
            await loop.sock_sendall(pair.sandbox, frames[start : start + 7])
            await asyncio.sleep(0)

        assert [(await pair.received.get())["n"] for _ in range(20)] == list(range(20))


@pytest.mark.asyncio
async def test_a_sandbox_that_reads_nothing_never_holds_the_host() -> None:
    async with _pair() as busy, _pair() as other:
        for n in range(200):
            busy.host.send({"type": "command", "n": n, "body": "x" * 65536})
        reader = await other.reader()
        other.host.send({"type": "command"})
        assert await read_frame(reader) == b'{"type": "command"}'

        late = await busy.reader()
        for n in range(200):
            payload = await read_frame(late)
            assert payload is not None
            assert json.loads(payload)["n"] == n


@pytest.mark.asyncio
async def test_connected_and_ready_are_separate_and_are_not_messages() -> None:
    async with _pair() as pair:
        pair.sandbox.sendall(encode_frame(b'{"type": "sandbox_connected", "pid": 1}'))
        assert (await pair.host.connected)["pid"] == 1
        assert not pair.host.ready.done()

        pair.sandbox.sendall(encode_frame(b'{"type": "sandbox_ready"}'))
        await pair.host.ready
        assert pair.received.empty()


@pytest.mark.asyncio
async def test_the_end_of_a_sandbox_is_reported_once_and_refuses_later_sends() -> None:
    async with _pair() as pair:
        pair.sandbox.sendall(encode_frame(b'{"type": "last"}'))
        pair.sandbox.close()

        await pair.ended.wait()
        assert pair.received.get_nowait() == {"type": "last"}
        with pytest.raises(SandboxChannelClosed):
            pair.host.send({"type": "command"})


@pytest.mark.asyncio
async def test_a_close_the_host_asked_for_is_not_a_sandbox_that_ended() -> None:
    async with _pair() as pair:
        pair.host.close()
        reader = await pair.reader()

        assert await read_frame(reader) is None
        assert not pair.ended.is_set()


@pytest.mark.parametrize(
    "payload", (b"not json", b"[1]", b"\xff"), ids=("text", "array", "bytes")
)
@pytest.mark.asyncio
async def test_an_invalid_message_ends_only_the_sandbox_that_sent_it(
    payload: bytes,
) -> None:
    async with _pair() as broken, _pair() as other:
        broken.sandbox.sendall(encode_frame(payload) + encode_frame(b'{"type": "x"}'))

        await broken.ended.wait()
        with pytest.raises(SandboxChannelProtocolError):
            await broken.host.connected
        assert broken.received.empty()

        other.sandbox.sendall(encode_frame(b'{"type": "reply"}'))
        assert await other.received.get() == {"type": "reply"}
        assert not other.ended.is_set()


@pytest.mark.asyncio
async def test_a_message_cut_short_by_a_death_is_never_delivered() -> None:
    async with _pair() as pair:
        pair.sandbox.sendall(struct.pack(">Q", 100) + b'{"type": "half"')
        pair.sandbox.close()

        await pair.ended.wait()
        assert pair.received.empty()


def test_a_program_the_sandbox_starts_never_holds_its_channel() -> None:
    """The channel is no standard stream, and no started program inherits it."""

    sandbox_source = """
import json, os, stat, subprocess, sys
from perdura.infra.runtime.sandbox.isolated_bootstrap import export_initial_view
channel = int(sys.argv.pop())
export_initial_view(channel)
probe = (
    "import json, os, stat\\n"
    "held = []\\n"
    "for name in os.listdir('/dev/fd'):\\n"
    "    try:\\n"
    "        if stat.S_ISSOCK(os.fstat(int(name)).st_mode): held.append(int(name))\\n"
    "    except OSError: pass\\n"
    "print(json.dumps(held))\\n"
)
started = subprocess.run(
    [sys.executable, "-c", probe], stdout=subprocess.PIPE, close_fds=False, check=True
)
os.write(channel, json.dumps({
    "started": json.loads(started.stdout),
    "own": stat.S_ISSOCK(os.fstat(channel).st_mode),
    "stdout": stat.S_ISSOCK(os.fstat(1).st_mode),
}).encode())
"""
    host, inherited = bootstrap_view_channel()
    with host:
        with inherited:
            process = subprocess.Popen(  # noqa: S603 - fixed interpreter and source
                [sys.executable, "-c", sandbox_source, str(inherited.fileno())],
                pass_fds=(inherited.fileno(),),
                env=subprocess_environment(),
            )
        try:
            host.settimeout(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            view, _ancillary, _flags, _address = host.recvmsg(
                128, socket.CMSG_SPACE(3 * 4)
            )
            assert view
            host.sendall(VIEW_EXPORT_ACK)
            observed = json.loads(host.recv(4096))
        finally:
            process.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)

    assert observed == {"started": [], "own": True, "stdout": False}
