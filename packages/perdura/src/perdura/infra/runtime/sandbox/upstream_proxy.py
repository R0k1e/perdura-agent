"""Bounded HTTP CONNECT and SOCKS5 transport for Task-owned external TCP egress."""

from __future__ import annotations

import base64
import ipaddress
import socket
import ssl
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager

import anyio
import httpcore
import httpx
from anyio.abc import ByteStream, SocketStream
from anyio.streams.tls import TLSStream
from perdura.abi.execution.network import (
    NetworkHttpTimeoutCaps,
    NetworkStreamPolicy,
    TaskEgressUpstreamProxy,
)


def _connect_target(address: str, port: int) -> str:
    if ":" in address and not address.startswith("["):
        return f"[{address}]:{port}"
    return f"{address}:{port}"


# httpcore's failures, as the httpx type a client stack answers. httpx's own
# transport states them this way; a transport that drives httpcore directly
# states them the same way, so a cut stream is a transport failure on every
# route. Subclasses come before their bases.
_HTTPX_FAILURE_FOR_HTTPCORE: tuple[
    tuple[type[Exception], type[httpx.TransportError]], ...
] = (
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.TimeoutException, httpx.TimeoutException),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.ProxyError, httpx.ProxyError),
    (httpcore.UnsupportedProtocol, httpx.UnsupportedProtocol),
    (httpcore.LocalProtocolError, httpx.LocalProtocolError),
    (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
    (httpcore.ProtocolError, httpx.ProtocolError),
)


@contextmanager
def _stated_as_httpx(request: httpx.Request) -> Iterator[None]:
    try:
        yield
    except httpcore.ConnectionNotAvailable as error:
        raise httpx.ConnectError(str(error), request=request) from error
    except Exception as error:
        for core_type, httpx_type in _HTTPX_FAILURE_FOR_HTTPCORE:
            if isinstance(error, core_type):
                raise httpx_type(str(error), request=request) from error
        raise


class _HttpcoreNetworkStream(httpcore.AsyncNetworkStream):
    """Adapt anyio's bounded stream contract to httpcore's HTTP/1.1 client."""

    def __init__(self, stream: ByteStream, *, policy: NetworkStreamPolicy) -> None:
        self._stream = stream
        self._policy = policy

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        limit = self._policy.idle_timeout_seconds if timeout is None else timeout
        try:
            with anyio.fail_after(limit):
                try:
                    return await self._stream.receive(max_bytes)
                except anyio.EndOfStream:
                    return b""
        except TimeoutError as error:
            raise httpcore.ReadTimeout("Task egress response read timed out") from error
        except (anyio.BrokenResourceError, anyio.ClosedResourceError, OSError) as error:
            raise httpcore.ReadError(
                f"Task egress response read failed: {type(error).__name__}: {error}"
            ) from error

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        limit = self._policy.idle_timeout_seconds if timeout is None else timeout
        try:
            with anyio.fail_after(limit):
                await self._stream.send(buffer)
        except TimeoutError as error:
            raise httpcore.WriteTimeout(
                "Task egress request write timed out"
            ) from error
        except (anyio.BrokenResourceError, anyio.ClosedResourceError, OSError) as error:
            raise httpcore.WriteError(
                f"Task egress request write failed: {type(error).__name__}: {error}"
            ) from error

    async def aclose(self) -> None:
        await self._stream.aclose()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> _HttpcoreNetworkStream:
        limit = self._policy.connect_timeout_seconds if timeout is None else timeout
        try:
            with anyio.fail_after(limit):
                tls_stream = await TLSStream.wrap(
                    self._stream,
                    ssl_context=ssl_context,
                    hostname=server_hostname,
                    standard_compatible=False,
                )
        except TimeoutError as error:
            raise httpcore.ConnectTimeout("Task egress TLS setup timed out") from error
        return _HttpcoreNetworkStream(tls_stream, policy=self._policy)

    def get_extra_info(self, info: str) -> object | None:
        del info
        return None


class _HttpcoreResponseStream(httpx.AsyncByteStream):
    def __init__(
        self,
        response: httpcore.Response,
        connection: httpcore.AsyncHTTP11Connection,
        request: httpx.Request,
    ) -> None:
        self._response = response
        self._connection = connection
        self._request = request
        self._closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            with _stated_as_httpx(self._request):
                async for chunk in self._response.aiter_stream():
                    yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._response.aclose()
        await self._connection.aclose()


class HTTPProxyTransport(httpx.AsyncBaseTransport):
    """HTTP transport that tunnels to admitted targets and preserves origin SNI."""

    def __init__(
        self,
        *,
        original: httpx.URL,
        addresses: tuple[str, ...],
        proxy: TaskEgressUpstreamProxy,
        trust: ssl.SSLContext,
        policy: NetworkStreamPolicy,
        timeouts: NetworkHttpTimeoutCaps,
    ) -> None:
        self._original = original
        self._addresses = addresses
        self._proxy = proxy
        self._trust = trust
        self._policy = policy
        self._timeouts = timeouts

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            with _stated_as_httpx(request):
                network_stream = await self._open_tunnel()
        except TimeoutError:
            raise
        except OSError as error:
            # A proxy that refused or dropped the tunnel never reached the
            # endpoint: the connection failure an httpx caller answers.
            raise httpx.ConnectError(str(error), request=request) from error
        core_url = httpcore.URL(
            scheme=self._original.raw_scheme,
            host=self._original.raw_host,
            port=self._original.port,
            target=self._original.raw_path,
        )
        core_request = httpcore.Request(
            method=request.method,
            url=core_url,
            headers=request.headers.raw,
            content=request.stream,
            extensions={"timeout": self._timeouts.model_dump(mode="python")},
        )
        connection = httpcore.AsyncHTTP11Connection(
            origin=core_url.origin,
            stream=network_stream,
            keepalive_expiry=0,
        )
        try:
            with _stated_as_httpx(request):
                response = await connection.handle_async_request(core_request)
        except BaseException:
            await connection.aclose()
            raise
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_HttpcoreResponseStream(response, connection, request),
            extensions=response.extensions,
            request=request,
        )

    async def _open_tunnel(self) -> httpcore.AsyncNetworkStream:
        with anyio.fail_after(self._timeouts.connect):
            socket_stream = await connect_tcp_via_proxy(
                self._addresses,
                self._original.port
                or (443 if self._original.scheme == "https" else 80),
                proxy=self._proxy,
                policy=self._policy,
            )
            network_stream: httpcore.AsyncNetworkStream = _HttpcoreNetworkStream(
                socket_stream,
                policy=self._policy,
            )
            try:
                if self._original.scheme == "https":
                    network_stream = await network_stream.start_tls(
                        self._trust,
                        server_hostname=self._original.raw_host.decode("ascii"),
                        timeout=self._timeouts.connect,
                    )
            except BaseException:
                with anyio.CancelScope(shield=True):
                    await socket_stream.aclose()
                raise
        return network_stream


async def _connect_proxy(
    proxy: TaskEgressUpstreamProxy,
    *,
    policy: NetworkStreamPolicy,
) -> SocketStream:
    try:
        with anyio.fail_after(policy.connect_timeout_seconds):
            return await anyio.connect_tcp(proxy.host, proxy.port)
    except TimeoutError as error:
        raise OSError(
            "upstream_proxy.py: proxy connection timed out; phase=connect"
        ) from error
    except OSError as error:
        raise OSError(
            "upstream_proxy.py: proxy connection failed; phase=connect"
        ) from error


async def _send_connect_request(
    stream: SocketStream,
    *,
    target: str,
    proxy: TaskEgressUpstreamProxy,
    policy: NetworkStreamPolicy,
) -> None:
    authorization = ""
    if proxy.username is not None:
        token = base64.b64encode(f"{proxy.username}:{proxy.password}".encode()).decode(
            "ascii"
        )
        authorization = f"Proxy-Authorization: Basic {token}\r\n"
    request = (
        f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
        f"{authorization}Proxy-Connection: Keep-Alive\r\n\r\n"
    ).encode("ascii")
    if len(request) > policy.header_bytes:
        raise OSError(
            "upstream_proxy.py: CONNECT request exceeds the transport header "
            f"limit; limit={policy.header_bytes} actual={len(request)}"
        )
    try:
        with anyio.fail_after(policy.idle_timeout_seconds):
            await stream.send(request)
    except TimeoutError as error:
        raise OSError(
            "upstream_proxy.py: CONNECT request timed out; phase=handshake"
        ) from error


async def _read_connect_response(
    stream: SocketStream,
    *,
    policy: NetworkStreamPolicy,
) -> None:
    response = bytearray()
    marker = b"\r\n\r\n"
    try:
        while marker not in response:
            if len(response) >= policy.header_bytes:
                raise OSError(
                    "upstream_proxy.py: CONNECT response exceeds the transport "
                    f"header limit; limit={policy.header_bytes}"
                )
            with anyio.fail_after(policy.idle_timeout_seconds):
                chunk = await stream.receive(1)
            if not chunk:
                raise OSError(
                    "upstream_proxy.py: proxy closed during CONNECT response; "
                    "phase=handshake"
                )
            response.extend(chunk)
    except anyio.EndOfStream as error:
        raise OSError(
            "upstream_proxy.py: proxy closed during CONNECT response; phase=handshake"
        ) from error
    except TimeoutError as error:
        raise OSError(
            "upstream_proxy.py: CONNECT response timed out; phase=handshake"
        ) from error

    status_line = bytes(response).split(marker, 1)[0].split(b"\r\n", 1)[0]
    fields = status_line.split(maxsplit=2)
    if len(fields) < 2 or not fields[1].isdigit():
        raise OSError(
            "upstream_proxy.py: proxy returned a malformed CONNECT response; "
            "phase=handshake"
        )
    status = int(fields[1])
    if not 200 <= status <= 299:
        raise OSError(
            f"upstream_proxy.py: proxy refused CONNECT; phase=handshake status={status}"
        )


async def _receive_exactly(
    stream: SocketStream,
    count: int,
    *,
    policy: NetworkStreamPolicy,
) -> bytes:
    received = bytearray()
    try:
        while len(received) < count:
            with anyio.fail_after(policy.idle_timeout_seconds):
                chunk = await stream.receive(count - len(received))
            received.extend(chunk)
    except anyio.EndOfStream as error:
        raise OSError(
            "upstream_proxy.py: proxy closed during the SOCKS5 handshake; "
            "phase=handshake"
        ) from error
    except TimeoutError as error:
        raise OSError(
            "upstream_proxy.py: SOCKS5 handshake timed out; phase=handshake"
        ) from error
    return bytes(received)


async def _send_all(
    stream: SocketStream, data: bytes, *, policy: NetworkStreamPolicy
) -> None:
    try:
        with anyio.fail_after(policy.idle_timeout_seconds):
            await stream.send(data)
    except TimeoutError as error:
        raise OSError(
            "upstream_proxy.py: SOCKS5 request timed out; phase=handshake"
        ) from error


def _socks5_address(address: str) -> bytes:
    """The SOCKS5 ATYP and address bytes for one IP literal or one name."""

    literal = address[1:-1] if address.startswith("[") else address
    try:
        ip = ipaddress.ip_address(literal)
    except ValueError:
        encoded = address.encode("idna")
        if not 1 <= len(encoded) <= 255:
            raise OSError(
                "upstream_proxy.py: SOCKS5 target name has an unsupported length"
            ) from None
        return b"\x03" + bytes([len(encoded)]) + encoded
    return (b"\x01" if ip.version == 4 else b"\x04") + ip.packed


async def _socks5_handshake(
    stream: SocketStream,
    *,
    address: str,
    port: int,
    proxy: TaskEgressUpstreamProxy,
    policy: NetworkStreamPolicy,
) -> None:
    username = proxy.username
    methods = b"\x00\x02" if username is not None else b"\x00"
    await _send_all(stream, b"\x05" + bytes([len(methods)]) + methods, policy=policy)
    version, method = await _receive_exactly(stream, 2, policy=policy)
    if version != 5 or method == 0xFF or method not in methods:
        raise OSError(
            "upstream_proxy.py: SOCKS5 proxy accepted no authentication method; "
            "phase=handshake"
        )
    if method == 2 and username is not None:
        user = username.encode("utf-8")
        secret = proxy.password.encode("utf-8")
        await _send_all(
            stream,
            b"\x01" + bytes([len(user)]) + user + bytes([len(secret)]) + secret,
            policy=policy,
        )
        _, status = await _receive_exactly(stream, 2, policy=policy)
        if status != 0:
            raise OSError(
                "upstream_proxy.py: SOCKS5 proxy refused the credentials; "
                "phase=handshake"
            )
    await _send_all(
        stream,
        b"\x05\x01\x00" + _socks5_address(address) + port.to_bytes(2, "big"),
        policy=policy,
    )
    version, reply, _, address_type = await _receive_exactly(stream, 4, policy=policy)
    if version != 5:
        raise OSError(
            "upstream_proxy.py: proxy returned a malformed SOCKS5 response; "
            "phase=handshake"
        )
    if reply != 0:
        raise OSError(
            f"upstream_proxy.py: proxy refused SOCKS5 CONNECT; phase=handshake "
            f"reply={reply}"
        )
    if address_type == 1:
        remaining = 4
    elif address_type == 4:
        remaining = 16
    elif address_type == 3:
        (remaining,) = await _receive_exactly(stream, 1, policy=policy)
    else:
        raise OSError(
            "upstream_proxy.py: proxy returned a malformed SOCKS5 response; "
            "phase=handshake"
        )
    await _receive_exactly(stream, remaining + 2, policy=policy)


async def _socks5_target(
    address: str, port: int, *, proxy: TaskEgressUpstreamProxy
) -> str:
    """The name a ``socks5`` proxy is given: resolved here, never by the proxy."""

    literal = address[1:-1] if address.startswith("[") else address
    try:
        ipaddress.ip_address(literal)
    except ValueError:
        pass
    else:
        return address
    if proxy.remote_dns:
        return address
    try:
        resolved = await anyio.getaddrinfo(address, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise OSError(
            "upstream_proxy.py: local resolution for a socks5 proxy failed; "
            "phase=resolve"
        ) from error
    if not resolved:
        raise OSError(
            "upstream_proxy.py: local resolution for a socks5 proxy found no address"
        )
    return str(resolved[0][4][0])


async def connect_tcp_via_proxy(
    addresses: tuple[str, ...],
    port: int,
    *,
    proxy: TaskEgressUpstreamProxy,
    policy: NetworkStreamPolicy,
) -> SocketStream:
    """Open a tunnel to one admitted address or proxy-resolved name.

    The proxy is an HTTP CONNECT proxy, or a SOCKS5 proxy: ``socks5`` resolves
    a name here and hands the proxy an address, ``socks5h`` hands it the name.
    """

    if not addresses:
        raise OSError(
            f"upstream_proxy.py: no admitted final target is available; port={port}"
        )
    last_error: OSError | None = None
    for address, another_remains in _pinned_attempts(addresses):
        stream: SocketStream | None = None
        try:
            stream = await _connect_proxy(proxy, policy=policy)
            if proxy.is_socks:
                target = await _socks5_target(address, port, proxy=proxy)
                await _socks5_handshake(
                    stream, address=target, port=port, proxy=proxy, policy=policy
                )
            else:
                target = _connect_target(address, port)
                await _send_connect_request(
                    stream, target=target, proxy=proxy, policy=policy
                )
                await _read_connect_response(stream, policy=policy)
            return stream
        except BaseException as error:
            if stream is not None:
                with anyio.CancelScope(shield=True):
                    await stream.aclose()
            if not isinstance(error, OSError):
                raise
            last_error = error
            if not another_remains:
                raise
    raise last_error or OSError(
        "upstream_proxy.py: no admitted final target accepted the proxy tunnel"
    )


def _pinned_attempts(addresses: tuple[str, ...]) -> Iterator[tuple[str, bool]]:
    for index, address in enumerate(addresses):
        yield address, index + 1 < len(addresses)
