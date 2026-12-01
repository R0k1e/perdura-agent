"""Streaming Network egress ports backed by test doubles."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import TracebackType

import httpx
from anyio import fail_after
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkByteStream,
    NetworkDestinationRequirement,
    NetworkEgressPort,
    NetworkHttpExchange,
    NetworkHttpRequestHead,
    NetworkHttpResponseHead,
    NetworkStreamPolicy,
)
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
    HostConfiguredEgressPort,
)


class TransportBackedEgress(NetworkEgressPort):
    """Carry ``open_http`` over one httpx transport double.

    The double stands in for an origin, not for the streaming contract: the
    exchange still hands the caller a block iterator it must consume.
    """

    def __init__(self, transport: httpx.AsyncBaseTransport) -> None:
        self._transport = transport

    @asynccontextmanager
    async def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AsyncIterator[NetworkHttpExchange]:
        payload = bytearray()
        async for block in body:
            payload.extend(block)
        request = httpx.Request(
            head.method,
            head.url,
            headers=list(head.headers),
            content=bytes(payload),
        )
        # The transport double begins the origin's response-header read here;
        # admission and request-body publication have already completed.
        with fail_after(head.timeouts.read):
            response = await self._transport.handle_async_request(request)
        try:
            yield NetworkHttpExchange(
                head=NetworkHttpResponseHead(
                    status_code=response.status_code,
                    headers=tuple(
                        (name, value)
                        for name, value in response.headers.multi_items()
                        if name.lower() != "content-encoding"
                    ),
                    url=head.url,
                ),
                body=_received_blocks(
                    response, DEFAULT_NETWORK_STREAM_POLICY.block_bytes
                ),
            )
        finally:
            await response.aclose()

    def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AbstractAsyncContextManager[NetworkByteStream]:
        return _transport_backed_tcp(self._transport, destination)


async def _received_blocks(
    response: httpx.Response, block_bytes: int
) -> AsyncIterator[bytes]:
    """The origin's body as it arrives, in blocks of at most ``block_bytes``.

    A double that streams its body hands each part on when it is produced,
    as a network origin would, instead of holding it until a block fills.
    """

    async for received in response.aiter_bytes():
        for start in range(0, len(received), block_bytes):
            yield received[start : start + block_bytes]


class ConfiguredTransportBackedEgress(TransportBackedEgress, HostConfiguredEgressPort):
    """Test Host egress owner that keeps the configured endpoint visible."""

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport,
        endpoint: NetworkDestinationRequirement,
    ) -> None:
        super().__init__(transport)
        self._endpoint = endpoint

    @property
    def endpoint(self) -> NetworkDestinationRequirement:
        return self._endpoint

    @property
    def policy(self) -> NetworkStreamPolicy:
        return DEFAULT_NETWORK_STREAM_POLICY


def configured_transport_egress(
    transport: httpx.AsyncBaseTransport,
) -> HostConfiguredEgressFactory:
    """Bind one test transport to every endpoint requested by a provider."""

    def _factory(endpoint: NetworkDestinationRequirement) -> HostConfiguredEgressPort:
        return ConfiguredTransportBackedEgress(transport, endpoint)

    return _factory


class _TransportBackedTcpStream(NetworkByteStream):
    def __init__(
        self,
        transport: httpx.AsyncBaseTransport,
        destination: NetworkDestinationRequirement,
    ) -> None:
        self._transport = transport
        self._destination = destination
        self._response = asyncio.Queue[bytes]()
        self._request_started = False

    async def send(self, data: bytes) -> None:
        if self._request_started:
            if data:
                raise AssertionError(
                    "_TransportBackedTcpStream.send: fixture supports one body-free "
                    f"request; destination={self._destination.matcher_candidate!r}"
                )
            return
        self._request_started = True
        request_line, raw_headers = data.split(b"\r\n", 1)
        method, target, _version = request_line.decode("latin-1").split(" ", 2)
        port = self._destination.port
        if port is None:
            raise ValueError(
                "_TransportBackedTcpStream.send: destination needs a port; "
                f"destination={self._destination.matcher_candidate!r}"
            )
        request = httpx.Request(
            method,
            f"http://{self._destination.host}:{port}{target}",
            headers=[
                tuple(line.decode("latin-1").split(":", 1))
                for line in raw_headers.split(b"\r\n")
                if line
            ],
        )
        response = await self._transport.handle_async_request(request)
        content = await response.aread()
        await response.aclose()
        headers = list(response.headers.multi_items())
        if "content-length" not in response.headers:
            headers.append(("content-length", str(len(content))))
        framed = (
            f"HTTP/1.1 {response.status_code} OK\r\n".encode("latin-1")
            + b"".join(
                f"{name}: {value}\r\n".encode("latin-1") for name, value in headers
            )
            + b"\r\n"
            + content
        )
        await self._response.put(framed)
        await self._response.put(b"")

    async def receive(self) -> bytes:
        return await self._response.get()

    async def send_eof(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


@asynccontextmanager
async def _transport_backed_tcp(
    transport: httpx.AsyncBaseTransport,
    destination: NetworkDestinationRequirement,
) -> AsyncIterator[NetworkByteStream]:
    yield _TransportBackedTcpStream(transport, destination)


class _NeverReadyExchange:
    """An exchange that announces it started and then never becomes ready."""

    def __init__(self, started: asyncio.Event) -> None:
        self._started = started

    async def __aenter__(self) -> NetworkHttpExchange:
        self._started.set()
        await asyncio.Event().wait()
        raise AssertionError("_NeverReadyExchange.__aenter__: unreachable")

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc, traceback


class BlockingEgress(NetworkEgressPort):
    """Open an exchange that never produces a response head."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AbstractAsyncContextManager[NetworkHttpExchange]:
        del head, body
        return _NeverReadyExchange(self.started)

    def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AbstractAsyncContextManager[NetworkByteStream]:
        raise AssertionError(
            "BlockingEgress.open_tcp: this double carries HTTP only; "
            f"destination={destination.matcher_candidate!r}"
        )


__all__ = ["BlockingEgress", "TransportBackedEgress"]
