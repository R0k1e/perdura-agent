"""The one connection between the Host and a sandbox process.

Each sandbox inherits one end of a private socketpair at its spawn and the
Host keeps the other. The pair has no address, so only those two processes can
use it, and one sandbox's failure never reaches another's connection. The same
pair first carries the bootstrap view and its acknowledgement; after that it
carries commands one way and replies, calls and events the other, each as one
frame: an eight-byte big-endian length and a JSON object of that many bytes.

The kernel closes a dead process's end, so an end of stream is the peer's end.
"""

from __future__ import annotations

import asyncio
import json
import queue
import select
import socket
import struct
import threading
from collections.abc import Callable
from typing import (
    Any,  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
)

from loguru import logger

_LENGTH = struct.Struct(">Q")

SANDBOX_CONNECTED = "sandbox_connected"
SANDBOX_READY = "sandbox_ready"


class SandboxChannelClosed(ConnectionError):
    """The sandbox's end of its channel is gone."""


class SandboxChannelProtocolError(RuntimeError):
    """The sandbox sent something that is not one JSON object frame."""


def encode_frame(payload: bytes) -> bytes:
    return _LENGTH.pack(len(payload)) + payload


async def read_frame(reader: asyncio.StreamReader) -> bytes | None:
    """One payload, or None when the other end closed."""

    try:
        header = await reader.readexactly(_LENGTH.size)
        return await reader.readexactly(_LENGTH.unpack(header)[0])
    except (asyncio.IncompleteReadError, ConnectionError):
        return None


class SandboxChannel(asyncio.Protocol):
    """The Host's end: every message of one sandbox process, in order.

    `on_message` receives each message on the event loop. `on_end` runs once
    when the sandbox's end closes or breaks the protocol, and never for a
    close this Host asked for.
    """

    def __init__(
        self,
        on_message: Callable[[dict[str, Any]], None],
        on_end: Callable[[], None],
    ) -> None:
        loop = asyncio.get_running_loop()
        self.connected: asyncio.Future[dict[str, Any]] = loop.create_future()
        self.ready: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._on_message = on_message
        self._on_end = on_end
        self._received = bytearray()
        self._transport: asyncio.Transport | None = None

    @classmethod
    async def open(
        cls,
        endpoint: socket.socket,
        *,
        on_message: Callable[[dict[str, Any]], None],
        on_end: Callable[[], None],
    ) -> SandboxChannel:
        """Take ownership of the Host's end of one sandbox's socketpair."""

        _, channel = await asyncio.get_running_loop().create_unix_connection(
            lambda: cls(on_message, on_end), sock=endpoint
        )
        return channel

    def send(self, msg: dict[str, Any]) -> None:
        """Queue one message; a busy sandbox reads it when it gets there."""

        transport = self._transport
        if transport is None or transport.is_closing():
            raise SandboxChannelClosed("the sandbox closed its end of the channel")
        transport.write(encode_frame(json.dumps(msg, ensure_ascii=False).encode()))

    @property
    def is_open(self) -> bool:
        """Whether both ends still hold the channel."""

        transport = self._transport
        return transport is not None and not transport.is_closing()

    def close(self) -> None:
        """Release this end without waiting for unsent messages."""

        transport, self._transport = self._transport, None
        if transport is not None:
            transport.abort()
        for handshake in (self.connected, self.ready):
            handshake.cancel()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if not isinstance(transport, asyncio.Transport):
            raise TypeError("A sandbox channel requires a stream transport")
        self._transport = transport

    def data_received(self, data: bytes) -> None:
        self._received += data
        position = 0
        try:
            # A handler can close this channel; nothing after that is delivered.
            while self._transport is not None:
                start = position + _LENGTH.size
                if len(self._received) < start:
                    break
                end = start + _LENGTH.unpack_from(self._received, position)[0]
                if len(self._received) < end:
                    break
                payload = bytes(memoryview(self._received)[start:end])
                position = end
                self._deliver(payload)
        except Exception as error:
            logger.opt(exception=error).error(
                "[sandbox.channel] the channel cannot continue after one message"
            )
            for handshake in (self.connected, self.ready):
                if not handshake.done():
                    handshake.set_exception(error)
                    # A boot that has moved past this wait never reads it.
                    handshake.exception()
            if self._transport is not None:
                self._transport.abort()
            self._received.clear()
            return
        del self._received[:position]

    def connection_lost(self, exc: Exception | None) -> None:
        if self._transport is None:
            return
        self._transport = None
        self._on_end()

    def _deliver(self, payload: bytes) -> None:
        try:
            msg = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise SandboxChannelProtocolError(
                f"the sandbox sent invalid JSON: {error}"
            ) from error
        if not isinstance(msg, dict):
            raise SandboxChannelProtocolError(
                f"the sandbox sent {type(msg).__name__}, not an object"
            )
        handshake = {
            SANDBOX_CONNECTED: self.connected,
            SANDBOX_READY: self.ready,
        }.get(str(msg.get("type")))
        if handshake is None:
            self._on_message(msg)
        elif not handshake.done():
            handshake.set_result(msg)


class SandboxChannelWriter:
    """The sandbox's sending side, on a thread of its own.

    A message leaves while the event loop is held by the Agent's code, and a
    Host that reads slowly never blocks that loop.
    """

    def __init__(self, endpoint: socket.socket) -> None:
        self._endpoint = endpoint
        self._queue: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="SandboxChannelWriter"
        )
        self._thread.start()

    def put(self, payload: bytes) -> None:
        self._queue.put(payload)

    def close(self, timeout: float) -> None:
        """Send what is queued, for at most `timeout` seconds."""

        self._queue.put(None)
        self._thread.join(timeout)

    def _run(self) -> None:
        writable = select.poll()
        writable.register(self._endpoint, select.POLLOUT)
        while (payload := self._queue.get()) is not None:
            unsent = memoryview(encode_frame(payload))
            while unsent:
                try:
                    unsent = unsent[self._endpoint.send(unsent) :]
                except BlockingIOError:
                    # The event loop's reader keeps this endpoint non-blocking.
                    writable.poll()
                except OSError as error:
                    # The Host is gone, and the reader ends this process.
                    logger.debug("[sandbox.channel] the Host closed: {}", error)
                    return


__all__ = [
    "SANDBOX_CONNECTED",
    "SANDBOX_READY",
    "SandboxChannel",
    "SandboxChannelClosed",
    "SandboxChannelProtocolError",
    "SandboxChannelWriter",
    "encode_frame",
    "read_frame",
]
