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
    LARGE_ATTACHMENT_BYTES,
    MESSAGE_TEXT_LIMIT_BYTES,
    AttachmentLimit,
    SandboxChannel,
    SandboxChannelClosed,
    SandboxChannelProtocolError,
    SandboxChannelWriter,
    encode_message,
    read_message,
)

_LIMITS = {
    "reply": AttachmentLimit(each=64 * 1024 * 1024, total=96 * 1024 * 1024),
    "value": AttachmentLimit(each=8, total=8),
}


class _Pair:
    """A Host channel and the raw endpoint a sandbox would have inherited."""

    def __init__(self, sandbox: socket.socket) -> None:
        self.sandbox = sandbox
        self.received: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.ended = asyncio.Event()
        self.refused: Exception | None = None
        self.host: SandboxChannel
        self._writers: list[asyncio.StreamWriter] = []

    def end(self, refused: Exception | None) -> None:
        self.refused = refused
        self.ended.set()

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


def _frame(message: dict[str, object]) -> bytes:
    return b"".join(encode_message(message))


@asynccontextmanager
async def _pair() -> AsyncIterator[_Pair]:
    host, sandbox = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    pair = _Pair(sandbox)
    pair.host = await SandboxChannel.open(
        host,
        on_message=pair.received.put_nowait,
        on_end=pair.end,
        attachment_limits=_LIMITS,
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

        attached = [body.encode(), b"", b"end"]
        writer.put(
            encode_message({"type": "reply", "body": body, "attachments": attached})
        )
        sent = asyncio.create_task(
            pair.host.send({"type": "command", "body": body, "attachments": attached})
        )

        assert await pair.received.get() == {
            "type": "reply",
            "body": body,
            "attachments": attached,
        }
        assert await read_message(reader) == {
            "type": "command",
            "body": body,
            "attachments": attached,
        }
        await sent
        writer.close(RUNTIME_OBSERVATION_BUDGET_SECONDS)


@pytest.mark.asyncio
async def test_messages_arrive_in_order_however_the_stream_is_cut() -> None:
    frames = b"".join(
        _frame({"type": "reply", "n": n, "attachments": [b"x" * n]}) for n in range(20)
    )
    async with _pair() as pair:
        loop = asyncio.get_running_loop()
        pair.sandbox.setblocking(False)
        for start in range(0, len(frames), 7):
            await loop.sock_sendall(pair.sandbox, frames[start : start + 7])
            await asyncio.sleep(0)

        assert [(await pair.received.get())["n"] for _ in range(20)] == list(range(20))


@pytest.mark.asyncio
async def test_senders_to_a_sandbox_that_reads_nothing_wait_in_order() -> None:
    async with _pair() as busy, _pair() as other:
        senders = [
            asyncio.create_task(
                busy.host.send({"type": "command", "n": n, "body": "x" * 65536})
            )
            for n in range(200)
        ]
        reader = await other.reader()
        await other.host.send({"type": "command"})
        assert await read_message(reader) == {"type": "command"}
        queued = [sender.done() for sender in senders]
        assert queued[0]
        assert not queued[-1]

        late = await busy.reader()
        for n in range(200):
            message = await read_message(late)
            assert message is not None
            assert message["n"] == n
        await asyncio.gather(*senders)


@pytest.mark.asyncio
async def test_a_waiting_sender_learns_that_the_sandbox_ended() -> None:
    async with _pair() as pair:
        message = {"type": "command", "attachments": [bytes(1 << 24)]}
        await pair.host.send(message)
        waiting = asyncio.create_task(pair.host.send(message))
        await asyncio.sleep(0)
        assert not waiting.done()

        pair.sandbox.close()
        with pytest.raises(SandboxChannelClosed):
            await waiting


@pytest.mark.asyncio
async def test_connected_and_ready_are_separate_and_are_not_messages() -> None:
    async with _pair() as pair:
        pair.sandbox.sendall(_frame({"type": "sandbox_connected", "pid": 1}))
        assert (await pair.host.connected)["pid"] == 1
        assert not pair.host.ready.done()

        pair.sandbox.sendall(_frame({"type": "sandbox_ready"}))
        await pair.host.ready
        assert pair.received.empty()


@pytest.mark.asyncio
async def test_the_end_of_a_sandbox_is_reported_once_and_refuses_later_sends() -> None:
    async with _pair() as pair:
        pair.sandbox.sendall(_frame({"type": "last"}))
        pair.sandbox.close()

        await pair.ended.wait()
        assert pair.received.get_nowait() == {"type": "last"}
        with pytest.raises(SandboxChannelClosed):
            await pair.host.send({"type": "command"})


@pytest.mark.asyncio
async def test_a_close_the_host_asked_for_is_not_a_sandbox_that_ended() -> None:
    async with _pair() as pair:
        pair.host.close()
        reader = await pair.reader()

        assert await read_message(reader) is None
        assert not pair.ended.is_set()


@pytest.mark.parametrize(
    "payload",
    (
        struct.pack(">QQ", 8, 0) + b"not json",
        struct.pack(">QQ", 3, 0) + b"[1]",
        struct.pack(">QQ", 1, 0) + b"\xff",
        struct.pack(">QQ", 21, 2) + b'{"attachments": [1]} ' + b"xx",
        struct.pack(">QQ", 21, 0) + b'{"attachments": [-1]}',
        struct.pack(">QQ", 2, 1) + b"{}" + b"x",
        struct.pack(">QQ", 1 << 63, 0),
        struct.pack(">QQ", MESSAGE_TEXT_LIMIT_BYTES + 1, 0),
        struct.pack(">QQ", 2, 1 << 63) + b"{}",
        _frame({"type": "command", "attachments": [b"x"]}),
        _frame({"type": "value", "attachments": [b"123456789"]}),
        _frame({"type": "value", "attachments": [b"12345", b"12345"]}),
    ),
    ids=(
        "text",
        "array",
        "bytes",
        "other-size",
        "negative-size",
        "unnamed-bytes",
        "endless-text",
        "long-text",
        "endless-attachment",
        "attachment-of-no-kind",
        "long-attachment",
        "long-sum",
    ),
)
@pytest.mark.asyncio
async def test_an_invalid_message_ends_only_the_sandbox_that_sent_it(
    payload: bytes,
) -> None:
    async with _pair() as broken, _pair() as other:
        broken.sandbox.sendall(payload + _frame({"type": "x"}))

        await broken.ended.wait()
        with pytest.raises(SandboxChannelProtocolError):
            await broken.host.connected
        assert broken.received.empty()
        assert isinstance(broken.refused, SandboxChannelProtocolError)

        other.sandbox.sendall(_frame({"type": "reply"}))
        assert await other.received.get() == {"type": "reply"}
        assert not other.ended.is_set()


@pytest.mark.parametrize("missing", (1, 9, 25))
@pytest.mark.asyncio
async def test_a_message_cut_short_by_a_death_is_never_delivered(missing: int) -> None:
    """Cut in the last attachment, in the one before it and in the text."""

    frame = _frame({"type": "reply", "attachments": [b"first", b"attached"]})
    async with _pair() as pair:
        pair.sandbox.sendall(_frame({"type": "whole"}) + frame[:-missing])
        pair.sandbox.close()

        await pair.ended.wait()
        assert pair.refused is None
        assert pair.received.get_nowait() == {"type": "whole"}
        assert pair.received.empty()


@pytest.mark.asyncio
async def test_large_attachments_keep_the_order_of_messages_up_to_the_end() -> None:
    large = [bytes([n]) * (LARGE_ATTACHMENT_BYTES + n) for n in range(3)]
    async with _pair() as pair:
        writer = SandboxChannelWriter(pair.sandbox)
        writer.put(encode_message({"type": "reply", "attachments": [*large, b"end"]}))
        writer.put(encode_message({"type": "reply", "attachments": [large[0]]}))
        writer.put(encode_message({"type": "last"}))
        await asyncio.to_thread(writer.close, RUNTIME_OBSERVATION_BUDGET_SECONDS)
        pair.sandbox.shutdown(socket.SHUT_RDWR)

        await pair.ended.wait()
        assert pair.received.get_nowait()["attachments"] == [*large, b"end"]
        assert pair.received.get_nowait()["attachments"] == [large[0]]
        assert pair.received.get_nowait() == {"type": "last"}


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


@pytest.mark.asyncio
async def test_a_flushed_view_can_change_without_changing_what_was_sent() -> None:
    value = bytearray(b"before" * (1024 * 1024))
    async with _pair() as pair:
        writer = SandboxChannelWriter(pair.sandbox)
        writer.put(encode_message({"type": "reply", "attachments": [value]}))
        await asyncio.to_thread(writer.flush)
        value[:] = bytes(len(value))
        # Nothing still holds a view: such a value could not change its size.
        value.clear()

        received = await pair.received.get()
        assert received["attachments"] == [b"before" * (1024 * 1024)]
        writer.close(RUNTIME_OBSERVATION_BUDGET_SECONDS)


@pytest.mark.asyncio
async def test_a_flush_ends_when_the_host_is_gone() -> None:
    async with _pair() as pair:
        writer = SandboxChannelWriter(pair.sandbox)
        pair.host.close()
        writer.put(encode_message({"type": "reply", "attachments": [bytes(1 << 22)]}))
        await asyncio.to_thread(writer.flush)
