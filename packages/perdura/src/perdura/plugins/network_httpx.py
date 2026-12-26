"""Carry an ``httpx`` client stack over one egress owner.

The sole authority for that adaptation. Every plugin-resident HTTP client — the
Web tool, the IM gateways, the model providers — reaches its owner through this
transport rather than building one of its own, so an endpoint decision is made
once, by the owner, and never by a client stack.

Neither direction is materialized on the async path: the request body is the
iterator ``httpx`` is already producing and the response body is the exchange's
own block iterator. The blocking path exists for the two synchronous provider
contracts (account usage and model discovery) and reads its response whole,
because a synchronous caller has no way to hold a live async exchange open.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack

import anyio
import httpx
from anyio.from_thread import BlockingPortal, start_blocking_portal
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkEgressPort,
    NetworkHttpRequestHead,
    NetworkHttpTimeoutCaps,
    NetworkStreamPolicy,
    network_body,
)
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
    NetworkEgressDenied,
    http_destination,
)


def egress_timeout(
    policy: NetworkStreamPolicy,
    *,
    timeout_seconds: float | None = None,
) -> httpx.Timeout:
    """The one client-stack timeout, read from the transfer policy.

    A client above this transport declares no timeout of its own: the policy
    the owner frames its streams by is the only one that governs the transfer.
    """

    connect_timeout = policy.connect_timeout_seconds
    idle_timeout = policy.idle_timeout_seconds
    if timeout_seconds is not None:
        connect_timeout = min(connect_timeout, timeout_seconds)
        idle_timeout = min(idle_timeout, timeout_seconds)
    return httpx.Timeout(
        connect=connect_timeout,
        read=idle_timeout,
        write=idle_timeout,
        pool=connect_timeout,
    )


def _request_body_stream(request: httpx.Request) -> AsyncIterator[bytes]:
    stream = request.stream
    if not isinstance(stream, httpx.AsyncByteStream):
        raise TypeError(
            "network_httpx.py:_request_body_stream: the async client stack "
            "must carry an async request body; "
            f"stream_type={type(stream).__name__} url={str(request.url)!r}"
        )
    return aiter(stream)


def _request_head(request: httpx.Request) -> NetworkHttpRequestHead:
    return NetworkHttpRequestHead(
        method=request.method,
        url=str(request.url),
        headers=tuple(request.headers.multi_items()),
        timeouts=NetworkHttpTimeoutCaps(
            connect=_request_timeout(request, "connect"),
            read=_request_timeout(request, "read"),
            write=_request_timeout(request, "write"),
            pool=_request_timeout(request, "pool"),
        ),
    )


def _request_timeout(request: httpx.Request, name: str) -> float | None:
    extension = request.extensions.get("timeout")
    if not isinstance(extension, Mapping):
        return None
    value = extension.get(name)
    if isinstance(value, int | float) and value > 0:
        return float(value)
    return None


async def _iter_with_timeout(
    stream: AsyncIterator[bytes],
    timeout_seconds: float | None,
) -> AsyncIterator[bytes]:
    iterator = aiter(stream)
    while True:
        try:
            if timeout_seconds is None:
                block = await anext(iterator)
            else:
                with anyio.fail_after(timeout_seconds):
                    block = await anext(iterator)
        except StopAsyncIteration:
            return
        yield block


class _ExchangeByteStream(httpx.AsyncByteStream):
    """Hold one open exchange for exactly as long as its response body lives."""

    def __init__(
        self,
        body: AsyncIterator[bytes],
        holder: AsyncExitStack,
        read_timeout: float | None,
    ) -> None:
        self._body = body
        self._holder = holder
        self._read_timeout = read_timeout

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for block in _iter_with_timeout(self._body, self._read_timeout):
            yield block

    async def aclose(self) -> None:
        # The owner of the exchange may cancel its reader, for a permission that
        # was taken back. Only the cancellation itself lets the owner say so.
        ended_by = sys.exception()
        if isinstance(ended_by, anyio.get_cancelled_exc_class()):
            await self._holder.__aexit__(
                type(ended_by), ended_by, ended_by.__traceback__
            )
        else:
            await self._holder.aclose()


class EgressAsyncTransport(httpx.AsyncBaseTransport):
    """Carry one async client stack over the streaming egress port."""

    def __init__(self, egress: NetworkEgressPort) -> None:
        self._egress = egress

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        holder = AsyncExitStack()
        try:
            exchange = await holder.enter_async_context(
                self._egress.open_http(
                    _request_head(request),
                    _iter_with_timeout(
                        _request_body_stream(request),
                        _request_timeout(request, "write"),
                    ),
                )
            )
        except BaseException:
            await holder.aclose()
            raise
        return httpx.Response(
            status_code=exchange.head.status_code,
            headers=list(exchange.head.headers),
            stream=_ExchangeByteStream(
                exchange.body,
                holder,
                _request_timeout(request, "read"),
            ),
            request=request,
        )


class _BlockingEgressTransport(httpx.BaseTransport):
    """Carry one synchronous client stack over the streaming egress port.

    The two synchronous provider contracts — account usage and model discovery
    — have no event loop of their own, so this owns one portal thread for the
    lifetime of the client and reads each response whole. Both contracts answer
    with a small JSON document, so there is no stream to hold open.
    """

    def __init__(self, egress: NetworkEgressPort) -> None:
        self._egress = egress
        self._portal_context = start_blocking_portal()
        self._portal: BlockingPortal = self._portal_context.__enter__()

    async def _collect(self, request: httpx.Request) -> httpx.Response:
        body = request.read()

        async with self._egress.open_http(
            _request_head(request),
            network_body(
                body,
                block_bytes=DEFAULT_NETWORK_STREAM_POLICY.block_bytes,
            ),
        ) as exchange:
            blocks = [block async for block in exchange.body]
        return httpx.Response(
            status_code=exchange.head.status_code,
            headers=list(exchange.head.headers),
            content=b"".join(blocks),
            request=request,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # An httpx transport states a failed connection as an httpx transport
        # error, which every synchronous caller already answers; a policy
        # denial stays the denial it is.
        try:
            return self._portal.call(self._collect, request)
        except NetworkEgressDenied:
            raise
        except OSError as error:
            raise httpx.ConnectError(str(error), request=request) from error

    def close(self) -> None:
        self._portal_context.__exit__(None, None, None)


def host_configured_client(
    egress: HostConfiguredEgressFactory,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
) -> httpx.AsyncClient:
    """An async client that can reach only the endpoint ``url`` names.

    ``egress`` is the Host-provided factory this plugin was handed; the owner
    it yields is closed over that one endpoint. A malformed host or port fails
    here — where an operator's configuration is read — rather than at the first
    connection attempt.

    Redirects are not followed: a new location is a new endpoint, and this
    owner carries one. A client that needs another endpoint asks the factory
    for another owner rather than being handed a wider one.
    """

    owner = egress(http_destination(url))
    return httpx.AsyncClient(
        transport=EgressAsyncTransport(owner),
        timeout=egress_timeout(owner.policy, timeout_seconds=timeout_seconds),
        headers=dict(headers or {}),
        follow_redirects=False,
    )


def host_configured_blocking_client(
    egress: HostConfiguredEgressFactory,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
) -> httpx.Client:
    """A synchronous client that can reach only the endpoint ``url`` names."""

    owner = egress(http_destination(url))
    return httpx.Client(
        transport=_BlockingEgressTransport(owner),
        timeout=egress_timeout(owner.policy),
        headers=dict(headers or {}),
        follow_redirects=False,
    )


__all__ = [
    "EgressAsyncTransport",
    "egress_timeout",
    "host_configured_blocking_client",
    "host_configured_client",
]
