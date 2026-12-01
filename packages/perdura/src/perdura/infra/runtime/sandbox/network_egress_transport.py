"""Streaming Unix bridge between a Task's network environment and the Host.

One server, one client, and the same frames in either direction: a confined
Task connects to the Host's authority, and the Host connects to the route a
Task's own network environment published. Which side listens is the only
difference, and a Unix socket crosses a network namespace either way.

One Unix connection carries exactly one exchange. Frames are
``<kind:1><length:4 big-endian><payload>``: JSON payloads carry only heads, and
``DATA`` payloads carry at most one transport block. No frame ever carries a
whole body, and no counter is compared with the cumulative size of a transfer.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from enum import IntEnum, StrEnum, unique
from functools import partial
from pathlib import Path
from typing import Annotated, Literal, Protocol

import anyio
from anyio.streams.memory import MemoryObjectSendStream
from perdura.abi.execution.network import (
    NetworkByteStream,
    NetworkDatagramSocket,
    NetworkDestinationRequirement,
    NetworkEgressPort,
    NetworkHttpAccess,
    NetworkHttpExchange,
    NetworkHttpRequestHead,
    NetworkHttpResponseHead,
    NetworkStreamPolicy,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


@unique
class EgressFrame(IntEnum):
    """Every frame kind the Unix egress bridge admits."""

    OPEN_HTTP = 1
    OPEN_TCP = 2
    DATA = 3
    EOF = 4
    HEAD = 5
    ERROR = 6
    READY = 7
    OPEN_UDP = 8
    ASK_LISTENING = 9
    LISTENING = 10


_FRAME_HEADER_BYTES = 5


async def _write_frame(
    writer: asyncio.StreamWriter,
    kind: EgressFrame,
    payload: bytes = b"",
) -> None:
    writer.write(bytes((kind.value,)) + len(payload).to_bytes(4, "big") + payload)
    await writer.drain()


async def _read_frame(
    reader: asyncio.StreamReader,
    *,
    policy: NetworkStreamPolicy,
) -> tuple[EgressFrame, bytes]:
    header = await reader.readexactly(_FRAME_HEADER_BYTES)
    kind = EgressFrame(header[0])
    size = int.from_bytes(header[1:], "big")
    limit = policy.block_bytes if kind is EgressFrame.DATA else policy.header_bytes
    if size > limit:
        raise OSError(
            "network_egress_transport.py:_read_frame: frame exceeds its transport "
            f"limit; kind={kind.name} limit={limit} actual={size}"
        )
    payload = await reader.readexactly(size) if size else b""
    return kind, payload


@unique
class EgressFailureKind(StrEnum):
    PERMISSION = "permission"
    STRUCTURAL = "structural"
    TRANSPORT = "transport"


class _PermissionFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EgressFailureKind.PERMISSION] = EgressFailureKind.PERMISSION
    message: str
    refusal: PermissionRefusal
    destination: NetworkDestinationRequirement | None = None


class _StructuralDenial(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EgressFailureKind.STRUCTURAL] = EgressFailureKind.STRUCTURAL
    message: str
    destination: NetworkDestinationRequirement | None = None


class _TransportFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EgressFailureKind.TRANSPORT] = EgressFailureKind.TRANSPORT
    message: str


_ERROR_ENVELOPE = TypeAdapter(
    Annotated[
        _PermissionFailure | _StructuralDenial | _TransportFailure,
        Field(discriminator="kind"),
    ]
)


def _denial_payload(error: NetworkEgressDenied) -> bytes:
    if error.refusal is None:
        return (
            _StructuralDenial(message=str(error), destination=error.destination)
            .model_dump_json()
            .encode("utf-8")
        )
    return (
        _PermissionFailure(
            message=str(error), refusal=error.refusal, destination=error.destination
        )
        .model_dump_json()
        .encode("utf-8")
    )


def _failure_message(error: BaseException) -> str:
    """Name the failure and, for a group, every leaf it actually carries."""

    if isinstance(error, BaseExceptionGroup):
        leaves = "; ".join(_failure_message(nested) for nested in error.exceptions)
        return f"{type(error).__name__}[{leaves}]"
    return f"{type(error).__name__}: {error}"


def _failure_payload(error: BaseException) -> bytes:
    return (
        _TransportFailure(message=_failure_message(error))
        .model_dump_json()
        .encode("utf-8")
    )


def _first_denial(error: BaseException) -> NetworkEgressDenied | None:
    """The one denial inside a possibly grouped failure, or ``None``."""

    if isinstance(error, NetworkEgressDenied):
        return error
    if isinstance(error, BaseExceptionGroup):
        for nested in error.exceptions:
            found = _first_denial(nested)
            if found is not None:
                return found
    return None


def _raise_remote_error(payload: bytes) -> None:
    envelope = _ERROR_ENVELOPE.validate_json(payload)
    if isinstance(envelope, _TransportFailure):
        raise OSError(
            "network_egress_transport.py: Host egress refused the stream; "
            f"reason={envelope.message}"
        )
    raise NetworkEgressDenied(
        envelope.message,
        refusal=envelope.refusal if isinstance(envelope, _PermissionFailure) else None,
        destination=envelope.destination,
    )


class NetworkDenialObserver(Protocol):
    """Observe one refusal the bound authority already decided.

    Purely an observer: it is called after the denial exists and cannot admit,
    alter, or re-decide it. Removing it changes nothing but what the Host
    remembers about the refusal.
    """

    def __call__(self, denial: NetworkEgressDenied) -> None: ...


class UnixEgressServer:
    """Listening stream endpoint; the bound authority is the only policy owner."""

    def __init__(
        self,
        *,
        path: Path,
        authority: NetworkEgressPort,
        denial_observer: NetworkDenialObserver | None = None,
        listening: Callable[[NetworkDestinationRequirement], Awaitable[bool]]
        | None = None,
    ) -> None:
        self._path = path
        self._authority = authority
        self._denial_observer = denial_observer
        self._listening = listening
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass
        self._server = await asyncio.start_unix_server(
            self._handle,
            path=str(self._path),
        )

    async def close(self) -> None:
        """Stop accepting, end the connections already open, then wait.

        ``wait_closed`` waits for every live handler, and a handler here is a
        proxy parked on a peer that may never speak again. Closing this endpoint
        means the sandbox that owned those connections is gone, so nothing can
        still arrive for them: they are ended rather than waited out.
        """
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            server.abort_clients()
            await server.wait_closed()
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        policy = self._authority.policy
        try:
            kind, payload = await _read_frame(reader, policy=policy)
            if kind is EgressFrame.OPEN_HTTP:
                await self._serve_http(reader, writer, payload)
            elif kind is EgressFrame.OPEN_TCP:
                await self._serve_tcp(reader, writer, payload)
            elif kind is EgressFrame.OPEN_UDP:
                await self._serve_udp(reader, writer, payload)
            elif kind is EgressFrame.ASK_LISTENING:
                await self._serve_listening(writer, payload)
            else:
                raise OSError(
                    "UnixEgressServer._handle: a connection must open with "
                    "OPEN_HTTP, OPEN_TCP, OPEN_UDP or ASK_LISTENING; "
                    f"kind={kind.name}"
                )
        except Exception as error:
            # Boundary normalization: a denial or upstream failure becomes one
            # structured ERROR frame instead of a torn connection.
            denial = _first_denial(error)
            if denial is not None and self._denial_observer is not None:
                self._denial_observer(denial)
            payload = (
                _denial_payload(denial)
                if denial is not None
                else _failure_payload(error)
            )
            if not writer.is_closing():
                with suppress(ConnectionError):
                    await _write_frame(writer, EgressFrame.ERROR, payload)
        finally:
            writer.close()
            # A write already failed above can only surface here: asyncio
            # defers a fatal write error onto this same close waiter rather
            # than raising it at the write call.
            with suppress(ConnectionError):
                await writer.wait_closed()

    async def _serve_listening(
        self,
        writer: asyncio.StreamWriter,
        payload: bytes,
    ) -> None:
        listening = self._listening
        if listening is None:
            raise OSError(
                "UnixEgressServer._serve_listening: this endpoint carries no "
                "listening table to ask"
            )
        destination = NetworkDestinationRequirement.model_validate_json(payload)
        answer = b"1" if await listening(destination) else b"0"
        await _write_frame(writer, EgressFrame.LISTENING, answer)

    async def _serve_http(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        payload: bytes,
    ) -> None:
        head = NetworkHttpRequestHead.model_validate_json(payload).model_copy(
            update={"access": NetworkHttpAccess.READ_WRITE}
        )
        policy = self._authority.policy
        async with self._authority.open_http(
            head,
            _request_body_frames(reader, policy=policy),
        ) as exchange:
            await _write_frame(
                writer,
                EgressFrame.HEAD,
                exchange.head.model_dump_json().encode("utf-8"),
            )
            await _forward_blocks(exchange.body, writer, depth=policy.queue_depth)

    async def _serve_tcp(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        payload: bytes,
    ) -> None:
        destination = NetworkDestinationRequirement.model_validate_json(payload)
        policy = self._authority.policy
        async with self._authority.open_tcp(destination) as upstream:
            await _write_frame(writer, EgressFrame.READY)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(_pump_frames_to_stream, reader, upstream, policy)
                tasks.start_soon(
                    partial(
                        _forward_blocks,
                        _upstream_blocks(upstream),
                        writer,
                        depth=policy.queue_depth,
                    )
                )

    async def _serve_udp(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        payload: bytes,
    ) -> None:
        destination = NetworkDestinationRequirement.model_validate_json(payload)
        policy = self._authority.policy
        async with self._authority.open_udp(destination) as upstream:
            await _write_frame(writer, EgressFrame.READY)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(_pump_frames_to_datagrams, reader, upstream, policy)
                tasks.start_soon(
                    partial(
                        _forward_blocks,
                        _datagram_blocks(upstream),
                        writer,
                        depth=policy.queue_depth,
                    )
                )


async def _request_body_frames(
    reader: asyncio.StreamReader,
    *,
    policy: NetworkStreamPolicy,
) -> AsyncIterator[bytes]:
    """Pull one request block per upstream demand, which is the backpressure."""

    while True:
        kind, payload = await _read_frame(reader, policy=policy)
        if kind is EgressFrame.EOF:
            return
        if kind is not EgressFrame.DATA:
            raise OSError(
                "network_egress_transport.py:_request_body_frames: expected DATA or "
                f"EOF while carrying a request body; kind={kind.name}"
            )
        yield payload


async def _pump_frames_to_stream(
    reader: asyncio.StreamReader,
    upstream: NetworkByteStream,
    policy: NetworkStreamPolicy,
) -> None:
    while True:
        kind, payload = await _read_frame(reader, policy=policy)
        if kind is EgressFrame.EOF:
            await upstream.send_eof()
            return
        if kind is not EgressFrame.DATA:
            raise OSError(
                "network_egress_transport.py:_pump_frames_to_stream: expected DATA "
                f"or EOF on an open byte stream; kind={kind.name}"
            )
        await upstream.send(payload)


async def _upstream_blocks(upstream: NetworkByteStream) -> AsyncIterator[bytes]:
    while True:
        block = await upstream.receive()
        if not block:
            return
        yield block


async def _pump_frames_to_datagrams(
    reader: asyncio.StreamReader,
    upstream: NetworkDatagramSocket,
    policy: NetworkStreamPolicy,
) -> None:
    while True:
        kind, payload = await _read_frame(reader, policy=policy)
        if kind is EgressFrame.EOF:
            return
        if kind is not EgressFrame.DATA:
            raise OSError(
                "network_egress_transport.py:_pump_frames_to_datagrams: expected "
                f"DATA or EOF on an open datagram flow; kind={kind.name}"
            )
        await upstream.send(payload)


async def _datagram_blocks(
    upstream: NetworkDatagramSocket,
) -> AsyncIterator[bytes]:
    while True:
        yield await upstream.receive()


async def _fill_window(
    blocks: AsyncIterator[bytes],
    window: MemoryObjectSendStream[bytes],
) -> None:
    async with window:
        async for block in blocks:
            await window.send(block)


async def _forward_blocks(
    blocks: AsyncIterator[bytes],
    writer: asyncio.StreamWriter,
    *,
    depth: int,
) -> None:
    """Carry blocks with at most ``depth`` of them read ahead of the peer.

    The bounded window is the backpressure: the producer stops once the peer
    stops draining, so memory stays block-sized whatever the transfer size is.
    """

    send_window, receive_window = anyio.create_memory_object_stream[bytes](
        max_buffer_size=depth
    )
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(_fill_window, blocks, send_window)
        async with receive_window:
            async for block in receive_window:
                await _write_frame(writer, EgressFrame.DATA, block)
    await _write_frame(writer, EgressFrame.EOF)


class _BridgeByteStream(NetworkByteStream):
    """Sandbox-side duplex stream carried as frames over one Unix connection."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        policy: NetworkStreamPolicy,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._policy = policy
        self._eof_sent = False

    async def send(self, data: bytes) -> None:
        if len(data) > self._policy.block_bytes:
            raise ValueError(
                "network_egress_transport.py:_BridgeByteStream.send: one block "
                f"exceeds the transport block size; "
                f"block_bytes={self._policy.block_bytes} actual={len(data)}"
            )
        await _write_frame(self._writer, EgressFrame.DATA, data)

    async def receive(self) -> bytes:
        kind, payload = await _read_frame(self._reader, policy=self._policy)
        if kind is EgressFrame.EOF:
            return b""
        if kind is EgressFrame.ERROR:
            _raise_remote_error(payload)
        if kind is not EgressFrame.DATA:
            raise OSError(
                "network_egress_transport.py:_BridgeByteStream.receive: expected "
                f"DATA, EOF, or ERROR; kind={kind.name}"
            )
        return payload

    async def send_eof(self) -> None:
        await _write_frame(self._writer, EgressFrame.EOF)
        self._eof_sent = True

    async def aclose(self) -> None:
        """Close the stream, sending the EOF frame a caller never sent itself.

        A caller that already called ``send_eof`` or that is unwinding past a
        remote-reported failure must not attempt a second, redundant write:
        the peer may already have ended its side of the connection, and that
        expected race is not this close's failure to report.
        """
        if not self._eof_sent and not self._writer.is_closing():
            with suppress(ConnectionError):
                await _write_frame(self._writer, EgressFrame.EOF)
        self._writer.close()
        # A write already failed above can only surface here: asyncio defers
        # a fatal write error onto this same close waiter rather than raising
        # it at the write call.
        with suppress(ConnectionError):
            await self._writer.wait_closed()


class _BridgeDatagramSocket(NetworkDatagramSocket):
    """Sandbox-side connected datagram flow carried over one Unix stream."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        policy: NetworkStreamPolicy,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._policy = policy

    async def send(self, data: bytes) -> None:
        if len(data) > self._policy.block_bytes:
            raise ValueError(
                "network_egress_transport.py:_BridgeDatagramSocket.send: one "
                "datagram exceeds the transport block size; "
                f"block_bytes={self._policy.block_bytes} actual={len(data)}"
            )
        await _write_frame(self._writer, EgressFrame.DATA, data)

    async def receive(self) -> bytes:
        kind, payload = await _read_frame(self._reader, policy=self._policy)
        if kind is EgressFrame.ERROR:
            _raise_remote_error(payload)
        if kind is not EgressFrame.DATA:
            raise OSError(
                "network_egress_transport.py:_BridgeDatagramSocket.receive: "
                f"expected DATA or ERROR; kind={kind.name}"
            )
        return payload

    async def aclose(self) -> None:
        if not self._writer.is_closing():
            await _write_frame(self._writer, EgressFrame.EOF)
        self._writer.close()
        await self._writer.wait_closed()


class UnixEgressClient(NetworkEgressPort):
    """The connecting side of the bridge: the same port, carried over Unix frames.

    A Unix socket is a filesystem object rather than a network one, so it
    crosses a network namespace untouched and either side may be the one that
    connects. A Task confined without a network stack reaches the Host authority
    this way, and the Host reaches a Task's own network environment the same way
    in the other direction; both are this one client against one
    :class:`UnixEgressServer`.
    """

    def __init__(
        self,
        *,
        socket_path: Path,
        policy: NetworkStreamPolicy,
    ) -> None:
        self._socket_path = socket_path
        self._policy = policy

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._policy

    async def has_listener(self, destination: NetworkDestinationRequirement) -> bool:
        """Whether the Task's own namespace has a socket listening for it."""

        reader, writer = await asyncio.open_unix_connection(str(self._socket_path))
        try:
            await _write_frame(
                writer,
                EgressFrame.ASK_LISTENING,
                destination.model_dump_json().encode("utf-8"),
            )
            kind, payload = await _read_frame(reader, policy=self._policy)
            if kind is EgressFrame.ERROR:
                _raise_remote_error(payload)
            if kind is not EgressFrame.LISTENING:
                raise OSError(
                    "UnixEgressClient.has_listener: expected LISTENING or ERROR; "
                    f"kind={kind.name} "
                    f"destination={destination.matcher_candidate!r}"
                )
            return payload == b"1"
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    @asynccontextmanager
    async def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AsyncIterator[NetworkHttpExchange]:
        reader, writer = await asyncio.open_unix_connection(str(self._socket_path))
        try:
            await _write_frame(
                writer,
                EgressFrame.OPEN_HTTP,
                head.model_dump_json().encode("utf-8"),
            )
            request_pump = asyncio.create_task(
                _send_request_body(writer, body, self._policy)
            )
            try:
                kind, payload = await _read_frame(reader, policy=self._policy)
                if kind is EgressFrame.ERROR:
                    _raise_remote_error(payload)
                if kind is not EgressFrame.HEAD:
                    raise OSError(
                        "UnixEgressClient.open_http: expected HEAD or ERROR; "
                        f"kind={kind.name} url={head.url!r}"
                    )
                yield NetworkHttpExchange(
                    head=NetworkHttpResponseHead.model_validate_json(payload),
                    body=_response_body_frames(reader, policy=self._policy),
                )
            finally:
                request_pump.cancel()
                await asyncio.gather(request_pump, return_exceptions=True)
        finally:
            writer.close()
            await writer.wait_closed()

    @asynccontextmanager
    async def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkByteStream]:
        reader, writer = await asyncio.open_unix_connection(str(self._socket_path))
        stream = _BridgeByteStream(reader, writer, policy=self._policy)
        try:
            await _write_frame(
                writer,
                EgressFrame.OPEN_TCP,
                destination.model_dump_json().encode("utf-8"),
            )
            kind, payload = await _read_frame(reader, policy=self._policy)
            if kind is EgressFrame.ERROR:
                _raise_remote_error(payload)
            if kind is not EgressFrame.READY:
                raise OSError(
                    "UnixEgressClient.open_tcp: expected READY or ERROR; "
                    f"kind={kind.name} "
                    f"destination={destination.matcher_candidate!r}"
                )
            yield stream
        finally:
            await stream.aclose()

    @asynccontextmanager
    async def open_udp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkDatagramSocket]:
        reader, writer = await asyncio.open_unix_connection(str(self._socket_path))
        datagrams = _BridgeDatagramSocket(reader, writer, policy=self._policy)
        try:
            await _write_frame(
                writer,
                EgressFrame.OPEN_UDP,
                destination.model_dump_json().encode("utf-8"),
            )
            kind, payload = await _read_frame(reader, policy=self._policy)
            if kind is EgressFrame.ERROR:
                _raise_remote_error(payload)
            if kind is not EgressFrame.READY:
                raise OSError(
                    "UnixEgressClient.open_udp: expected READY or ERROR; "
                    f"kind={kind.name} "
                    f"destination={destination.matcher_candidate!r}"
                )
            yield datagrams
        finally:
            await datagrams.aclose()


async def _send_request_body(
    writer: asyncio.StreamWriter,
    body: AsyncIterator[bytes],
    policy: NetworkStreamPolicy,
) -> None:
    async for block in body:
        if len(block) > policy.block_bytes:
            raise ValueError(
                "network_egress_transport.py:_send_request_body: one block exceeds "
                f"the transport block size; block_bytes={policy.block_bytes} "
                f"actual={len(block)}"
            )
        await _write_frame(writer, EgressFrame.DATA, block)
    await _write_frame(writer, EgressFrame.EOF)


async def _response_body_frames(
    reader: asyncio.StreamReader,
    *,
    policy: NetworkStreamPolicy,
) -> AsyncIterator[bytes]:
    while True:
        kind, payload = await _read_frame(reader, policy=policy)
        if kind is EgressFrame.EOF:
            return
        if kind is EgressFrame.ERROR:
            _raise_remote_error(payload)
        if kind is not EgressFrame.DATA:
            raise OSError(
                "network_egress_transport.py:_response_body_frames: expected DATA, "
                f"EOF, or ERROR while carrying a response body; kind={kind.name}"
            )
        yield payload


__all__ = [
    "EgressFrame",
    "NetworkDenialObserver",
    "UnixEgressClient",
    "UnixEgressServer",
]
