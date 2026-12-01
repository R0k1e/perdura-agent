"""Protocol-neutral streaming HTTP proxy transport."""

from __future__ import annotations

import asyncio
from typing import Protocol

from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkByteStream,
    NetworkDestinationRequirement,
    NetworkEgressPort,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied

_CLIENT_BLOCK_BYTES = 64 * 1024
_DENIED_HTTP_BODY = b"This endpoint is not covered by the active Network authority.\n"
_DENIED_HTTP_RESPONSE = (
    b"HTTP/1.1 403 Forbidden\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"Content-Length: "
    + str(len(_DENIED_HTTP_BODY)).encode("ascii")
    + b"\r\nConnection: close\r\n\r\n"
    + _DENIED_HTTP_BODY
)
_HOP_BY_HOP_HEADERS = frozenset(
    {
        b"connection",
        b"proxy-connection",
        b"proxy-authorization",
        b"proxy-authenticate",
        b"keep-alive",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
    }
)


class EgressResolver(Protocol):
    def __call__(
        self, destination: NetworkDestinationRequirement
    ) -> NetworkEgressPort: ...


class HttpEgressResolver(Protocol):
    def __call__(
        self, destination: NetworkDestinationRequirement
    ) -> NetworkEgressPort: ...


class RequestAdmission(Protocol):
    """Judge one plain-HTTP request before it leaves for its destination.

    The proxy forces `Connection: close`, so each upstream connection carries
    exactly one request and this sees every one. Raise `NetworkEgressDenied` to
    refuse; a CONNECT tunnel is opaque and is judged as `method="CONNECT"`.
    """

    def __call__(
        self, destination: NetworkDestinationRequirement, method: str, path: str
    ) -> None: ...


class DenialReporter(Protocol):
    def __call__(self, endpoint: str, denied: NetworkEgressDenied) -> None: ...


def destination(host: str, port: int) -> NetworkDestinationRequirement:
    return NetworkDestinationRequirement(
        host=host,
        port=port,
    )


class StreamingProxyConnection:
    """Carry one proxy connection through a caller-owned egress authority."""

    def __init__(
        self,
        *,
        resolve_egress: EgressResolver,
        report_denial: DenialReporter,
        respond_to_denial: bool = True,
        admit_request: RequestAdmission | None = None,
        resolve_http_egress: HttpEgressResolver | None = None,
    ) -> None:
        self._resolve_http_egress = resolve_http_egress
        self._admit_request = admit_request
        self._resolve_egress = resolve_egress
        self._report_denial = report_denial
        self._respond_to_denial = respond_to_denial

    def _http_egress(
        self, destination: NetworkDestinationRequirement
    ) -> NetworkEgressPort:
        resolver = self._resolve_http_egress
        return (
            self._resolve_egress(destination)
            if resolver is None
            else resolver(destination)
        )

    async def carry(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        first = await reader.read(1)
        if not first:
            return
        await self.carry_with_first(reader, writer, first)

    async def carry_with_first(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        first: bytes,
    ) -> None:
        if not first:
            raise ValueError(
                "StreamingProxyConnection.carry_with_first: expected first byte; "
                "actual=empty"
            )
        await self._carry_http_proxy(reader, writer, first)

    async def _carry_http_proxy(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        first: bytes,
    ) -> None:
        request_line = first + await reader.readuntil(b"\r\n")
        method, target, _version = request_line.decode("latin-1").split(" ", 2)
        if method.upper() == "CONNECT":
            await _read_headers(reader)
            host, port = _split_authority(target, default_port=443)
            requested = destination(host, port)
            try:
                if self._admit_request is not None:
                    self._admit_request(requested, "CONNECT", "")
                async with self._http_egress(requested).open_tcp(requested) as upstream:
                    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    await writer.drain()
                    await pump(reader, writer, upstream)
            except NetworkEgressDenied as denied:
                # Record before releasing the client with the denial response.
                # Otherwise a short-lived command (curl is one example) can
                # exit and let its Shell invocation close the ledger before
                # this handler reaches the observer after ``drain``.
                self._report_denial(f"{host}:{port}", denied)
                if self._respond_to_denial:
                    writer.write(_DENIED_HTTP_RESPONSE)
                    await writer.drain()
            return
        if (
            self._resolve_http_egress is not None
            and target.partition("://")[0].lower() != "http"
        ):
            raise ValueError(
                "Browser absolute proxy requests require an HTTP target; HTTPS uses CONNECT"
            )
        authority, path = _split_absolute_target(target)
        host, port = _split_authority(authority, default_port=80)
        requested = destination(host, port)
        head = _origin_form_head(method, path, await _read_headers(reader))
        try:
            if self._admit_request is not None:
                self._admit_request(requested, method.upper(), path)
            async with self._http_egress(requested).open_tcp(requested) as upstream:
                await upstream.send(head)
                await pump(reader, writer, upstream)
        except NetworkEgressDenied as denied:
            # See the CONNECT path above: the denial must be observable before
            # the HTTP client is allowed to finish its failed request.
            self._report_denial(f"{host}:{port}", denied)
            if self._respond_to_denial:
                writer.write(_DENIED_HTTP_RESPONSE)
                await writer.drain()


async def pump(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    upstream: NetworkByteStream,
) -> None:
    to_upstream = asyncio.create_task(_pump_to_upstream(reader, upstream))
    try:
        await _pump_to_client(upstream, writer)
    finally:
        to_upstream.cancel()
        await asyncio.gather(to_upstream, return_exceptions=True)


async def _pump_to_upstream(
    reader: asyncio.StreamReader,
    upstream: NetworkByteStream,
) -> None:
    while True:
        block = await reader.read(_CLIENT_BLOCK_BYTES)
        if not block:
            await upstream.send_eof()
            return
        await upstream.send(block)


async def _pump_to_client(
    upstream: NetworkByteStream,
    writer: asyncio.StreamWriter,
) -> None:
    while True:
        block = await upstream.receive()
        if not block:
            if writer.can_write_eof():
                writer.write_eof()
            return
        writer.write(block)
        await writer.drain()


async def _read_headers(reader: asyncio.StreamReader) -> list[bytes]:
    headers: list[bytes] = []
    consumed = 0
    while True:
        line = await reader.readuntil(b"\r\n")
        consumed += len(line)
        if consumed > DEFAULT_NETWORK_STREAM_POLICY.header_bytes:
            raise ValueError(
                "network_proxy.py:_read_headers: header block exceeds limit; "
                f"limit={DEFAULT_NETWORK_STREAM_POLICY.header_bytes} consumed={consumed}"
            )
        if line == b"\r\n":
            return headers
        headers.append(line)


def _origin_form_head(method: str, path: str, headers: list[bytes]) -> bytes:
    forwarded = [
        header
        for header in headers
        if header.split(b":", 1)[0].strip().lower() not in _HOP_BY_HOP_HEADERS
    ]
    return (
        f"{method} {path} HTTP/1.1\r\n".encode("latin-1")
        + b"".join(forwarded)
        + b"Connection: close\r\n\r\n"
    )


def _split_authority(authority: str, *, default_port: int) -> tuple[str, int]:
    if authority.startswith("["):
        host, _separator, tail = authority[1:].partition("]")
        return host, int(tail[1:]) if tail.startswith(":") else default_port
    host, separator, port = authority.rpartition(":")
    if not separator:
        return port, default_port
    return host, int(port)


def _split_absolute_target(target: str) -> tuple[str, str]:
    _scheme, separator, remainder = target.partition("://")
    if not separator:
        raise ValueError(
            "network_proxy.py:_split_absolute_target: expected absolute proxy target; "
            f"target={target!r}"
        )
    authority, slash, path = remainder.partition("/")
    return authority, f"{slash}{path}" if slash else "/"


__all__ = ["RequestAdmission", "StreamingProxyConnection", "destination", "pump"]
