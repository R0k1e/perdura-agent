"""The one connection between the Host and a sandbox process.

Each sandbox inherits one end of a private socketpair at its spawn and the
Host keeps the other. The pair has no address, so only those two processes can
use it, and one sandbox's failure never reaches another's connection. The same
pair first carries the bootstrap view and its acknowledgement; after that it
carries commands one way and replies, calls and events the other, each as one
frame: two eight-byte big-endian lengths, a JSON object of the first length and
raw bytes of the second. The raw bytes are the message's `attachments`, whose
sizes the JSON lists: a namespace, an argument or a value crosses as it is and
never passes through the JSON text.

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
from collections.abc import Callable, Sequence
from typing import (
    Any,  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
)

from loguru import logger

_HEADER = struct.Struct(">QQ")

SANDBOX_CONNECTED = "sandbox_connected"
SANDBOX_READY = "sandbox_ready"

# How often a sandbox waiting for its last bytes to leave asks whether the
# thread that sends them still runs. It ends when the Host's end is gone.
_FLUSH_CHECK_SECONDS = 1.0


class SandboxChannelClosed(ConnectionError):
    """The sandbox's end of its channel is gone."""


class SandboxChannelProtocolError(RuntimeError):
    """The other end sent something that is not one message."""


type ChannelMessage = dict[str, Any]


def encode_message(
    msg: ChannelMessage, *, default: Callable[[object], object] | None = None
) -> list[bytes | memoryview]:
    """The parts of one frame, in order; an attachment is never copied.

    `attachments`, when the message has any, are bytes or views of bytes.
    """

    attachments = [memoryview(item) for item in msg.get("attachments", ())]
    sizes = [attachment.nbytes for attachment in attachments]
    payload = json.dumps(
        {**msg, "attachments": sizes} if sizes else msg,
        ensure_ascii=False,
        default=default,
    ).encode()
    return [_HEADER.pack(len(payload), sum(sizes)) + payload, *attachments]


def _decode_message(payload: bytes, attached: bytes | memoryview) -> ChannelMessage:
    """One message, its `attachments` read from the bytes after the JSON."""

    try:
        msg = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SandboxChannelProtocolError(
            f"a message is not valid JSON: {error}"
        ) from error
    if not isinstance(msg, dict):
        raise SandboxChannelProtocolError(
            f"a message is {type(msg).__name__}, not an object"
        )
    sizes = msg.get("attachments", [])
    if not isinstance(sizes, list) or not all(
        type(size) is int and size >= 0 for size in sizes
    ):
        raise SandboxChannelProtocolError("a message's attachments must list sizes")
    if sum(sizes) != len(attached):
        raise SandboxChannelProtocolError(
            f"a message names {sum(sizes)} attached bytes and brings {len(attached)}"
        )
    if sizes:
        start = 0
        msg["attachments"] = attachments = []
        for size in sizes:
            attachments.append(bytes(attached[start : start + size]))
            start += size
    return msg


async def read_message(reader: asyncio.StreamReader) -> ChannelMessage | None:
    """One message, or None when the other end closed."""

    try:
        header = await reader.readexactly(_HEADER.size)
        payload_size, attached_size = _HEADER.unpack(header)
        payload = await reader.readexactly(payload_size)
        attached = await reader.readexactly(attached_size)
    except (asyncio.IncompleteReadError, ConnectionError):
        return None
    return _decode_message(payload, attached)


class SandboxChannel(asyncio.Protocol):
    """The Host's end: every message of one sandbox process, in order.

    `on_message` receives each message on the event loop. `on_end` runs once
    when the sandbox's end closes or breaks the protocol, and never for a
    close this Host asked for.
    """

    def __init__(
        self,
        on_message: Callable[[ChannelMessage], None],
        on_end: Callable[[], None],
    ) -> None:
        loop = asyncio.get_running_loop()
        self.connected: asyncio.Future[ChannelMessage] = loop.create_future()
        self.ready: asyncio.Future[ChannelMessage] = loop.create_future()
        self._on_message = on_message
        self._on_end = on_end
        self._received = bytearray()
        self._transport: asyncio.Transport | None = None

    @classmethod
    async def open(
        cls,
        endpoint: socket.socket,
        *,
        on_message: Callable[[ChannelMessage], None],
        on_end: Callable[[], None],
    ) -> SandboxChannel:
        """Take ownership of the Host's end of one sandbox's socketpair."""

        _, channel = await asyncio.get_running_loop().create_unix_connection(
            lambda: cls(on_message, on_end), sock=endpoint
        )
        return channel

    def send(self, msg: ChannelMessage) -> None:
        """Queue one message; a busy sandbox reads it when it gets there."""

        transport = self._transport
        if transport is None or transport.is_closing():
            raise SandboxChannelClosed("the sandbox closed its end of the channel")
        transport.writelines(encode_message(msg))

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
                start = position + _HEADER.size
                if len(self._received) < start:
                    break
                body = start + _HEADER.unpack_from(self._received, position)[0]
                end = body + _HEADER.unpack_from(self._received, position)[1]
                if len(self._received) < end:
                    break
                with memoryview(self._received) as received:
                    msg = _decode_message(
                        bytes(received[start:body]), received[body:end]
                    )
                position = end
                self._deliver(msg)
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

    def _deliver(self, msg: ChannelMessage) -> None:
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
        self._queue: queue.SimpleQueue[
            Sequence[bytes | memoryview] | threading.Event | None
        ] = queue.SimpleQueue()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="SandboxChannelWriter"
        )
        self._thread.start()

    def put(self, message: Sequence[bytes | memoryview]) -> None:
        """Queue one message that `encode_message` returned."""

        self._queue.put(message)

    def flush(self) -> None:
        """Wait until everything queued has left, or the Host is gone.

        An attachment can be a view of a live value; after this it is free to
        change again.
        """

        sent = threading.Event()
        self._queue.put(sent)
        while not sent.wait(_FLUSH_CHECK_SECONDS) and self._thread.is_alive():
            pass

    def close(self, timeout: float) -> None:
        """Send what is queued, for at most `timeout` seconds."""

        self._queue.put(None)
        self._thread.join(timeout)

    def _run(self) -> None:
        writable = select.poll()
        writable.register(self._endpoint, select.POLLOUT)
        while (message := self._queue.get()) is not None:
            if isinstance(message, threading.Event):
                message.set()
                continue
            for part in message:
                if not self._send(part, writable):
                    return

    def _send(self, part: bytes | memoryview, writable: select.poll) -> bool:
        unsent = memoryview(part)
        while unsent:
            try:
                unsent = unsent[self._endpoint.send(unsent) :]
            except BlockingIOError:
                # The event loop's reader keeps this endpoint non-blocking.
                writable.poll()
            except OSError as error:
                # The Host is gone, and the reader ends this process.
                logger.debug("[sandbox.channel] the Host closed: {}", error)
                return False
        return True


__all__ = [
    "SANDBOX_CONNECTED",
    "SANDBOX_READY",
    "SandboxChannel",
    "SandboxChannelClosed",
    "SandboxChannelProtocolError",
    "SandboxChannelWriter",
    "encode_message",
    "read_message",
]
