"""Lightweight stream and loopback primitives shared by the Host and gateway.

The transparent Task gateway runs as its own process per Shell session inside
the Task's network namespace. It carries raw TCP streams, UDP datagrams and
loopback routing without evaluating Host permission policy or speaking HTTP/TLS.
Keeping these stream adapters and loopback routing rules here lets both the
gateway and ``network_egress`` share one implementation without pulling Host
policy, kernel Instance rows or ``httpx`` into the gateway process.
"""

from __future__ import annotations

import ipaddress
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import anyio
from anyio.abc import ConnectedUDPSocket, SocketStream
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkByteStream,
    NetworkDatagramSocket,
    NetworkDestinationRequirement,
    NetworkEgressPort,
    NetworkHttpExchange,
    NetworkHttpRequestHead,
    NetworkStreamPolicy,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied, http_destination

_TASK_LOCAL_LOOPBACK_ADDRESSES = ("127.0.0.1", "::1")


def required_port(
    destination: NetworkDestinationRequirement,
    *,
    location: str,
) -> int:
    """The concrete port a live connection needs, or a refusal naming the ask."""

    port = destination.port
    if port is None:
        raise ValueError(
            f"{location}: a live connection needs a concrete port; "
            f"destination={destination.matcher_candidate!r}"
        )
    return port


def source_for(address: str, source_address: str | None) -> str | None:
    """The local address a connection to ``address`` binds, if any.

    A source address is an IPv4 literal, so it applies to an IPv4 target only;
    an IPv6 target is connected from whatever address the stack picks.
    """

    if source_address is None:
        return None
    try:
        target = ipaddress.ip_address(address)
    except ValueError:
        return None
    return source_address if target.version == 4 else None


def pinned_attempts(addresses: tuple[str, ...]) -> Iterator[tuple[str, bool]]:
    """Each pinned address, with whether another one remains after it."""

    for index, address in enumerate(addresses):
        yield address, index + 1 < len(addresses)


def task_local_addresses(destination: NetworkDestinationRequirement) -> tuple[str, ...]:
    """Where a Task's own network environment answers for one destination.

    An address literal is connected to as written, because it already names one
    of the loopback addresses. A name is connected to on both families, in that
    order, because a Task binds one of them and every spelling of the Task's own
    environment is one identity.
    """

    try:
        ipaddress.ip_address(destination.host)
    except ValueError:
        return _TASK_LOCAL_LOOPBACK_ADDRESSES
    return (destination.host,)


def require_task_local_destination(
    destination: NetworkDestinationRequirement,
    *,
    location: str,
) -> None:
    """Refuse any destination outside the Task's own network environment."""

    if destination.names_task_network_environment:
        return
    raise NetworkEgressDenied(
        f"{location}: this owner carries only the Task's own network environment; "
        "expected=a task-local destination "
        f"requested={destination.matcher_candidate!r}"
    )


class UpstreamByteStream(NetworkByteStream):
    """Backpressured adapter over one live upstream socket."""

    def __init__(
        self,
        stream: SocketStream,
        *,
        policy: NetworkStreamPolicy,
    ) -> None:
        self._stream = stream
        self._policy = policy

    async def send(self, data: bytes) -> None:
        if len(data) > self._policy.block_bytes:
            raise ValueError(
                "loopback_egress.py:UpstreamByteStream.send: one block exceeds "
                f"the transport block size; block_bytes={self._policy.block_bytes} "
                f"actual={len(data)}"
            )
        with anyio.fail_after(self._policy.idle_timeout_seconds):
            await self._stream.send(data)

    async def receive(self) -> bytes:
        with anyio.fail_after(self._policy.idle_timeout_seconds):
            try:
                return await self._stream.receive(self._policy.block_bytes)
            except anyio.EndOfStream:
                # Boundary normalization: the contract's one end-of-stream value.
                return b""

    async def send_eof(self) -> None:
        await self._stream.send_eof()

    async def aclose(self) -> None:
        await self._stream.aclose()


class UpstreamDatagramSocket(NetworkDatagramSocket):
    """Backpressured adapter over one connected upstream UDP socket."""

    def __init__(
        self,
        socket: ConnectedUDPSocket,
        *,
        policy: NetworkStreamPolicy,
    ) -> None:
        self._socket = socket
        self._policy = policy

    async def send(self, data: bytes) -> None:
        if len(data) > self._policy.block_bytes:
            raise ValueError(
                "loopback_egress.py:UpstreamDatagramSocket.send: one datagram "
                "exceeds the transport block size; "
                f"block_bytes={self._policy.block_bytes} actual={len(data)}"
            )
        with anyio.fail_after(self._policy.idle_timeout_seconds):
            await self._socket.send(data)

    async def receive(self) -> bytes:
        with anyio.fail_after(self._policy.idle_timeout_seconds):
            return await self._socket.receive()

    async def aclose(self) -> None:
        await self._socket.aclose()


async def connect_tcp_pinned(
    addresses: tuple[str, ...],
    port: int,
    *,
    policy: NetworkStreamPolicy,
    source_address: str | None = None,
) -> SocketStream:
    """Connect to the first pinned address that accepts."""

    for address, another_remains in pinned_attempts(addresses):
        try:
            with anyio.fail_after(policy.connect_timeout_seconds):
                return await anyio.connect_tcp(
                    address,
                    port,
                    local_host=source_for(address, source_address),
                )
        except OSError:
            if not another_remains:
                raise
    raise OSError(
        "loopback_egress.py:connect_tcp_pinned: an admitted endpoint "
        f"carries no address to connect to; port={port} addresses={addresses!r}"
    )


@asynccontextmanager
async def connect_direct_tcp(
    addresses: tuple[str, ...],
    port: int,
    *,
    policy: NetworkStreamPolicy,
    source_address: str | None = None,
) -> AsyncIterator[NetworkByteStream]:
    """Carry one already-admitted direct TCP stream, framed by ``policy``."""

    stream = await connect_tcp_pinned(
        addresses,
        port,
        policy=policy,
        source_address=source_address,
    )
    upstream = UpstreamByteStream(stream, policy=policy)
    try:
        yield upstream
    finally:
        await upstream.aclose()


@asynccontextmanager
async def connect_udp(
    addresses: tuple[str, ...],
    port: int,
    *,
    policy: NetworkStreamPolicy,
) -> AsyncIterator[NetworkDatagramSocket]:
    """Carry one already-admitted connected UDP flow, framed by ``policy``."""

    if not addresses:
        raise OSError(
            "loopback_egress.py:connect_udp: resolution returned no addresses; "
            f"port={port}"
        )
    with anyio.fail_after(policy.connect_timeout_seconds):
        socket = await anyio.create_connected_udp_socket(
            remote_host=addresses[0], remote_port=port
        )
    upstream = UpstreamDatagramSocket(socket, policy=policy)
    try:
        yield upstream
    finally:
        await upstream.aclose()


class TaskLoopbackStreamEgress(NetworkEgressPort):
    """Serve raw TCP and UDP loopback streams inside a Task's own namespace.

    No permission is evaluated and no denial is recorded: traffic inside the
    Task's own network environment is not a policy event, so this owner has no
    permission input at all. HTTP framing and TLS never run here; Host-side
    HTTP tools reach a Task-local server by opening a TCP stream through this
    owner and speaking HTTP/TLS on the Host.
    """

    def __init__(
        self,
        *,
        policy: NetworkStreamPolicy = DEFAULT_NETWORK_STREAM_POLICY,
        source_address: str | None = None,
    ) -> None:
        self._policy = policy
        self._source_address = source_address

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._policy

    def _require_task_local(
        self,
        destination: NetworkDestinationRequirement,
    ) -> None:
        require_task_local_destination(
            destination,
            location="loopback_egress.py:TaskLoopbackStreamEgress._require_task_local",
        )

    def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AbstractAsyncContextManager[NetworkHttpExchange]:
        del head, body
        raise ValueError(
            "loopback_egress.py:TaskLoopbackStreamEgress.open_http: raw "
            "loopback stream egress carries TCP and UDP only; open_http runs "
            "on the Host over open_tcp"
        )

    @asynccontextmanager
    async def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkByteStream]:
        self._require_task_local(destination)
        port = required_port(
            destination,
            location="loopback_egress.py:TaskLoopbackStreamEgress.open_tcp",
        )
        async with connect_direct_tcp(
            task_local_addresses(destination),
            port,
            policy=self._policy,
            source_address=self._source_address,
        ) as stream:
            yield stream

    @asynccontextmanager
    async def open_udp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkDatagramSocket]:
        self._require_task_local(destination)
        port = required_port(
            destination,
            location="loopback_egress.py:TaskLoopbackStreamEgress.open_udp",
        )
        async with connect_udp(
            task_local_addresses(destination),
            port,
            policy=self._policy,
        ) as datagrams:
            yield datagrams


TaskListening = Callable[[NetworkDestinationRequirement], Awaitable[bool]]
"""Whether a socket listens in the Task's own network namespace for a destination."""


class LoopbackRouting(NetworkEgressPort):
    """Choose, per loopback destination, the Task's own listener or the Host's.

    A destination is served by ``task`` when a socket is listening for it in the
    Task's own network namespace and by ``host`` otherwise. Which one is decided
    by reading the listening table, never by connecting, so a one-shot Task
    server is not consumed and a request body is never consumed by an attempt
    that is then repeated. A datagram has no listener to read and stays in the
    Task's namespace.
    """

    def __init__(
        self,
        *,
        task: NetworkEgressPort,
        host: NetworkEgressPort,
        listening: TaskListening,
    ) -> None:
        self._task = task
        self._host = host
        self._listening = listening

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._task.policy

    async def _chosen(
        self, destination: NetworkDestinationRequirement
    ) -> NetworkEgressPort:
        return self._task if await self._listening(destination) else self._host

    @asynccontextmanager
    async def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AsyncIterator[NetworkHttpExchange]:
        chosen = await self._chosen(http_destination(head.url))
        async with chosen.open_http(head, body) as exchange:
            yield exchange

    @asynccontextmanager
    async def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkByteStream]:
        chosen = await self._chosen(destination)
        async with chosen.open_tcp(destination) as stream:
            yield stream

    @asynccontextmanager
    async def open_udp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkDatagramSocket]:
        async with self._task.open_udp(destination) as datagrams:
            yield datagrams


__all__ = [
    "LoopbackRouting",
    "TaskListening",
    "TaskLoopbackStreamEgress",
    "UpstreamByteStream",
    "UpstreamDatagramSocket",
    "connect_direct_tcp",
    "connect_tcp_pinned",
    "connect_udp",
    "pinned_attempts",
    "require_task_local_destination",
    "required_port",
    "source_for",
    "task_local_addresses",
]
