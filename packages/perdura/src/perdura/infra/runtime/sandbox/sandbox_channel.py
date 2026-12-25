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

Code in the sandbox can write to its end itself, so the Host reads a frame as
untrusted: a header or a list of sizes above the Host's own limits ends that
sandbox before its bytes are kept.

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
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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

# The most JSON text one message to the Host can have.
MESSAGE_TEXT_LIMIT_BYTES = 256 * 1024 * 1024
# From this size on, copying or hashing attached bytes is work for a thread:
# below it the event loop is held for less than a thread hand-over costs.
LARGE_ATTACHMENT_BYTES = 1024 * 1024
# The bytes queued to one sandbox above which its next sender waits.
_SEND_QUEUE_BYTES = 1024 * 1024


class SandboxChannelClosed(ConnectionError):
    """The sandbox's end of its channel is gone."""


class SandboxChannelProtocolError(RuntimeError):
    """The other end sent something that is not one message."""


class SandboxMessageTooLarge(ValueError):
    """A message's JSON text is over what the Host reads."""


type ChannelMessage = dict[str, Any]


@dataclass(frozen=True)
class AttachmentLimit:
    """The most one kind of message can attach: each attachment, and their sum."""

    each: int
    total: int


def encode_message(
    msg: ChannelMessage,
    *,
    default: Callable[[object], object] | None = None,
    text_limit: int | None = None,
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
    if text_limit is not None and len(payload) > text_limit:
        raise SandboxMessageTooLarge(
            f"a {msg.get('type')} message is {len(payload)} bytes of text, over "
            f"the limit of {text_limit} bytes"
        )
    return [_HEADER.pack(len(payload), sum(sizes)) + payload, *attachments]


def _decode_text(payload: bytes, attached: int) -> tuple[ChannelMessage, list[int]]:
    """One message without its attachments, and the size of each."""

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
    if sum(sizes) != attached:
        raise SandboxChannelProtocolError(
            f"a message names {sum(sizes)} attached bytes and brings {attached}"
        )
    return msg, sizes


async def read_message(reader: asyncio.StreamReader) -> ChannelMessage | None:
    """One message, or None when the other end closed."""

    try:
        header = await reader.readexactly(_HEADER.size)
        payload_size, attached_size = _HEADER.unpack(header)
        msg, sizes = _decode_text(await reader.readexactly(payload_size), attached_size)
        if sizes:
            msg["attachments"] = [await reader.readexactly(size) for size in sizes]
    except (asyncio.IncompleteReadError, ConnectionError):
        return None
    return msg


class SandboxChannel(asyncio.Protocol):
    """The Host's end: every message of one sandbox process, in order.

    `on_message` receives each message on the event loop. `on_end` runs once
    when the sandbox's end closes, or with the error that made this Host end
    it, and never for a close this Host asked for. `attachment_limits` names
    the kinds of message that can attach bytes; any other kind attaches none.
    """

    def __init__(
        self,
        on_message: Callable[[ChannelMessage], None],
        on_end: Callable[[Exception | None], None],
        attachment_limits: Mapping[str, AttachmentLimit],
    ) -> None:
        loop = asyncio.get_running_loop()
        self.connected: asyncio.Future[ChannelMessage] = loop.create_future()
        self.ready: asyncio.Future[ChannelMessage] = loop.create_future()
        self._loop = loop
        self._on_message = on_message
        self._on_end = on_end
        self._limits = attachment_limits
        self._most_attached = max(
            (limit.total for limit in attachment_limits.values()), default=0
        )
        self._transport: asyncio.Transport | None = None
        self._failure: Exception | None = None
        self._closed = False
        self._lost = False
        # What arrived and is not read yet, and the frame being read: the sizes
        # of its text and attachments, then its message and those still to come.
        self._received: deque[bytes] = deque()
        self._received_size = 0
        # How much of the first piece is read already.
        self._taken = 0
        self._header: tuple[int, int] | None = None
        self._message: ChannelMessage | None = None
        self._sizes: deque[int] = deque()
        self._joining = False
        # One sender at a time, and only while the queue to the sandbox is short.
        self._turn = asyncio.Lock()
        self._writable = asyncio.Event()
        self._writable.set()

    @classmethod
    async def open(
        cls,
        endpoint: socket.socket,
        *,
        on_message: Callable[[ChannelMessage], None],
        on_end: Callable[[Exception | None], None],
        attachment_limits: Mapping[str, AttachmentLimit],
    ) -> SandboxChannel:
        """Take ownership of the Host's end of one sandbox's socketpair."""

        _, channel = await asyncio.get_running_loop().create_unix_connection(
            lambda: cls(on_message, on_end, attachment_limits), sock=endpoint
        )
        return channel

    async def send(self, msg: ChannelMessage) -> None:
        """Queue one message, after waiting while a busy sandbox has enough to read."""

        async with self._turn:
            await self._writable.wait()
            transport = self._transport
            if transport is None or transport.is_closing():
                raise SandboxChannelClosed("the sandbox closed its end of the channel")
            transport.writelines(encode_message(msg))

    @property
    def is_open(self) -> bool:
        """Whether both ends still hold the channel and nothing was refused."""

        transport = self._transport
        return (
            transport is not None
            and not transport.is_closing()
            and self._failure is None
        )

    def close(self) -> None:
        """Release this end without waiting for unsent messages."""

        self._closed = True
        self._drop_received()
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.abort()
        self._writable.set()
        for handshake in (self.connected, self.ready):
            handshake.cancel()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if not isinstance(transport, asyncio.Transport):
            raise TypeError("A sandbox channel requires a stream transport")
        transport.set_write_buffer_limits(high=_SEND_QUEUE_BYTES)
        self._transport = transport

    def pause_writing(self) -> None:
        self._writable.clear()

    def resume_writing(self) -> None:
        self._writable.set()

    def data_received(self, data: bytes) -> None:
        if self._closed or self._failure is not None:
            return
        self._received.append(data)
        self._received_size += len(data)
        self._read_frames()

    def connection_lost(self, exc: Exception | None) -> None:
        self._transport = None
        self._lost = True
        self._writable.set()
        self._report_end()

    def _report_end(self) -> None:
        if self._lost and not self._closed and not self._joining:
            self._closed = True
            self._drop_received()
            self._on_end(self._failure)

    def _read_frames(self) -> None:
        """Deliver every message that has arrived whole."""

        try:
            # A handler can close this channel; nothing after that is delivered.
            while not (self._closed or self._joining) and self._read_part():
                pass
        except Exception as error:
            self._fail(error)

    def _read_part(self) -> bool:
        """Read the next part of a frame; False while it has not all arrived."""

        if self._header is None:
            if self._received_size < _HEADER.size:
                return False
            text, attached = _HEADER.unpack(b"".join(self._take(_HEADER.size)))
            if text > MESSAGE_TEXT_LIMIT_BYTES or attached > self._most_attached:
                raise SandboxChannelProtocolError(
                    f"a message announces {text} bytes of text and {attached} "
                    f"attached; limits={MESSAGE_TEXT_LIMIT_BYTES} and "
                    f"{self._most_attached}"
                )
            self._header = text, attached
        elif self._message is None:
            text, attached = self._header
            if self._received_size < text:
                return False
            msg, sizes = _decode_text(b"".join(self._take(text)), attached)
            limit = self._limits.get(str(msg.get("type")), AttachmentLimit(0, 0))
            if attached > limit.total or any(size > limit.each for size in sizes):
                raise SandboxChannelProtocolError(
                    f"a {msg.get('type')} message attaches {attached} bytes, the "
                    f"largest {max(sizes)}; limits={limit.total} and {limit.each}"
                )
            self._message = msg
            self._sizes.extend(sizes)
            if sizes:
                msg["attachments"] = []
        elif self._sizes:
            if self._received_size < self._sizes[0]:
                return False
            size = self._sizes.popleft()
            parts = self._take(size)
            if size < LARGE_ATTACHMENT_BYTES:
                self._message["attachments"].append(b"".join(parts))
            else:
                self._join_in_a_thread(parts)
        else:
            msg, self._message, self._header = self._message, None, None
            self._deliver(msg)
        return True

    def _take(self, size: int) -> list[bytes]:
        """The next `size` received bytes, as the pieces they came in."""

        parts: list[bytes] = []
        self._received_size -= size
        while size:
            piece = self._received[0]
            part = piece[self._taken : self._taken + size]
            self._taken += len(part)
            if self._taken == len(piece):
                self._received.popleft()
                self._taken = 0
            parts.append(part)
            size -= len(part)
        return parts

    def _join_in_a_thread(self, parts: list[bytes]) -> None:
        """Make one attachment of its pieces while the event loop goes on."""

        self._joining = True
        if self._transport is not None:
            self._transport.pause_reading()
        joined = self._loop.run_in_executor(None, b"".join, parts)
        joined.add_done_callback(self._joined)

    def _joined(self, joined: asyncio.Future[bytes]) -> None:
        self._joining = False
        if self._closed or joined.cancelled():
            return
        error = joined.exception()
        if error is not None:
            self._fail(SandboxChannelProtocolError(f"a message was lost: {error}"))
        elif self._message is not None:
            self._message["attachments"].append(joined.result())
            self._read_frames()
        transport = self._transport
        if not self._joining and transport is not None and not transport.is_closing():
            transport.resume_reading()
        self._report_end()

    def _drop_received(self) -> None:
        self._received.clear()
        self._received_size = self._taken = 0
        self._sizes.clear()
        self._message = None

    def _fail(self, error: Exception) -> None:
        logger.opt(exception=error).error(
            "[sandbox.channel] the channel cannot continue after one message"
        )
        self._failure = error
        self._drop_received()
        for handshake in (self.connected, self.ready):
            if not handshake.done():
                handshake.set_exception(error)
                # A boot that has moved past this wait never reads it.
                handshake.exception()
        if self._transport is not None:
            self._transport.abort()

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
        while self._send_next(writable):
            pass

    def _send_next(self, writable: select.poll) -> bool:
        """Send one queued message; False when this thread has no more to do.

        An attachment is a view of a live value, so nothing here may name it
        once it has left: every name of it ends with this call.
        """

        message = self._queue.get()
        if message is None:
            return False
        if isinstance(message, threading.Event):
            message.set()
            return True
        return all(self._send(part, writable) for part in message)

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
    "LARGE_ATTACHMENT_BYTES",
    "MESSAGE_TEXT_LIMIT_BYTES",
    "SANDBOX_CONNECTED",
    "SANDBOX_READY",
    "AttachmentLimit",
    "ChannelMessage",
    "SandboxChannel",
    "SandboxChannelClosed",
    "SandboxChannelProtocolError",
    "SandboxChannelWriter",
    "SandboxMessageTooLarge",
    "encode_message",
    "read_message",
]
