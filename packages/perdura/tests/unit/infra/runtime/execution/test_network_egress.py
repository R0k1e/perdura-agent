"""Both Network egress owners stream and never aggregate.

Every case drives the real port against a real local origin, because the
property under test is that no layer holds a whole body: a double that returns
bytes would satisfy a buffered implementation just as well as a streaming one.
The closing cases put the two owners side by side on one endpoint, which is
where the difference between them is observable at all.

The resolution and trust cases are driven the same way. The one boundary they
stand in for is the Host resolver, because a name that answers differently the
second time cannot be arranged any other way; everything below it — the socket,
the handshake, the certificate — is real.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import ssl
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from anyio.abc import ByteStream
from anyio.streams.tls import TLSStream
from helpers.http_connect_proxy import http_connect_proxy
from helpers.network_object_admission import (
    EndpointPolicyAdmission,
    endpoint_authority,
    endpoint_rule,
)
from helpers.reset_origin import ResetThenServeOrigin
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import create_tls_material
from helpers.streaming_origin import EchoOrigin, StreamingOrigin, block_payload
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkByteStream,
    NetworkDestinationRequirement,
    NetworkHttpRequestHead,
    NetworkStreamPolicy,
    TaskEgressUpstreamProxy,
    network_body,
)
from perdura.abi.execution.process_environment import (
    OPENSSL_CERTIFICATE_FILE_ENV_NAME,
    OUTBOUND_TLS_DIRECTORY_ENV_NAME,
    EnvironmentBoundaryError,
)
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.permission_refusal import DeniedPermissionRefusal
from perdura.infra.runtime.sandbox.network_egress import (
    HostConfiguredEgress,
    TaskEgressAuthority,
)

_BLOCK_BYTES = DEFAULT_NETWORK_STREAM_POLICY.block_bytes
_TRANSFER_BYTES = 40 * 1024 * 1024
_UPLOAD_BLOCK_BYTES = 4 * 1024 * 1024


def _permission(
    host: str,
    port: int,
    *,
    level: PermissionLevel = PermissionLevel.READ_WRITE,
) -> ObjectPermissionRule:
    return endpoint_rule(host, port, level=level)


def _requirements(error: NetworkEgressDenied) -> tuple[PermissionRequirement, ...]:
    assert error.refusal is not None
    return error.refusal.requirements


def _head(method: str, url: str) -> NetworkHttpRequestHead:
    return NetworkHttpRequestHead(method=method, url=url)


def _empty_body() -> AsyncIterator[bytes]:
    return network_body(b"", block_bytes=_BLOCK_BYTES)


class _AnyioBridge(ByteStream):
    """Expose one ``NetworkByteStream`` to anyio's TLS layer."""

    def __init__(self, stream: NetworkByteStream) -> None:
        self._stream = stream

    async def send(self, item: bytes) -> None:
        await self._stream.send(bytes(item))

    async def receive(self, max_bytes: int = 65536) -> bytes:
        del max_bytes
        block = await self._stream.receive()
        if not block:
            raise anyio.EndOfStream
        return block

    async def send_eof(self) -> None:
        await self._stream.send_eof()

    async def aclose(self) -> None:
        await self._stream.aclose()

    @property
    def extra_attributes(self) -> dict[object, object]:
        return {}


@pytest.fixture
def origin() -> Iterator[StreamingOrigin]:
    with StreamingOrigin() as running:
        yield running


def _authority(origin: StreamingOrigin) -> TaskEgressAuthority:
    return endpoint_authority(rules=(_permission("0.0.0.0", origin.port),))


def _network_off() -> TaskEgressAuthority:
    """Network off and approval never: the refusal happens before DNS."""

    return endpoint_authority(
        network=False,
        approval=ApprovalPolicy.NEVER,
    )


@pytest.mark.anyio
async def test_a_permitted_endpoint_streams_its_response_blocks(
    origin: StreamingOrigin,
) -> None:
    authority = _authority(origin)

    async with authority.open_http(
        _head("GET", origin.url("/hello")), _empty_body()
    ) as exchange:
        blocks = [block async for block in exchange.body]

    assert exchange.head.status_code == 200
    assert exchange.head.header_values("content-type") == ("text/plain",)
    assert b"".join(blocks) == b"hello"


@pytest.mark.anyio
async def test_an_unpermitted_endpoint_never_reaches_upstream(
    origin: StreamingOrigin,
) -> None:
    """Network off refuses the endpoint before the origin is contacted."""

    authority = _network_off()

    with pytest.raises(NetworkEgressDenied) as denial:
        async with authority.open_http(
            _head("GET", origin.url("/hello")), _empty_body()
        ):
            pass

    [requested] = _requirements(denial.value)
    assert requested.object == _permission("0.0.0.0", origin.port).object
    assert requested.level is PermissionLevel.READ_WRITE
    assert origin.upload_total == 0


@pytest.mark.anyio
async def test_network_off_refuses_get_and_post_before_upstream(
    origin: StreamingOrigin,
) -> None:
    """Both methods are the same network leaving, refused before the origin."""

    authority = _network_off()
    denials = []
    for method in ("GET", "POST"):
        with pytest.raises(NetworkEgressDenied) as denial:
            async with authority.open_http(
                _head(method, origin.url("/hello")), _empty_body()
            ):
                pass
        denials.append(_requirements(denial.value))

    assert denials[0][0].object == denials[1][0].object
    assert (denials[0][0].level, denials[1][0].level) == (
        PermissionLevel.READ_WRITE,
        PermissionLevel.READ_WRITE,
    )


@pytest.mark.anyio
async def test_network_off_refuses_before_contact_even_when_a_rule_is_stored(
    origin: StreamingOrigin,
) -> None:
    """A stored rule, including NONE, does not admit a leaving while network is off."""

    authority = endpoint_authority(
        rules=(
            _permission("0.0.0.0", origin.port),
            _permission("0.0.0.0", origin.port, level=PermissionLevel.NONE),
        ),
        network=False,
        approval=ApprovalPolicy.NEVER,
    )

    with pytest.raises(NetworkEgressDenied) as denial:
        async with authority.open_http(
            _head("GET", origin.url("/hello")), _empty_body()
        ):
            pass

    assert isinstance(denial.value.refusal, DeniedPermissionRefusal)
    assert origin.upload_total == 0


@pytest.mark.anyio
async def test_a_forty_mib_response_arrives_without_any_cumulative_check(
    origin: StreamingOrigin,
) -> None:
    """Forty MiB is four times the deleted response ceiling and is not compared."""

    authority = _authority(origin)
    count = _TRANSFER_BYTES // _UPLOAD_BLOCK_BYTES
    received = 0
    largest = 0

    async with authority.open_http(
        _head("GET", origin.url(f"/blocks?count={count}&size={_UPLOAD_BLOCK_BYTES}")),
        _empty_body(),
    ) as exchange:
        async for block in exchange.body:
            received += len(block)
            largest = max(largest, len(block))

    assert received == _TRANSFER_BYTES
    assert received > _BLOCK_BYTES
    assert largest <= _BLOCK_BYTES


@pytest.mark.anyio
async def test_a_forty_mib_request_body_is_pulled_block_by_block(
    origin: StreamingOrigin,
) -> None:
    """The producer is still producing when the origin has already received."""

    authority = _authority(origin)
    total_blocks = _TRANSFER_BYTES // _UPLOAD_BLOCK_BYTES
    produced = 0
    produced_when_origin_first_received: int | None = None

    async def body() -> AsyncIterator[bytes]:
        nonlocal produced, produced_when_origin_first_received
        block = block_payload(_UPLOAD_BLOCK_BYTES)
        for index in range(total_blocks):
            yield block
            produced += 1
            if index == 0:
                await asyncio.to_thread(origin.first_upload_block.wait, 30.0)
                produced_when_origin_first_received = produced

    async with authority.open_http(
        _head("POST", origin.url("/upload")), body()
    ) as exchange:
        async for _ in exchange.body:
            pass

    assert origin.first_upload_block.is_set()
    assert produced_when_origin_first_received == 1
    assert produced == total_blocks
    assert origin.upload_total == _TRANSFER_BYTES


@pytest.mark.anyio
async def test_a_gated_origin_delivers_its_first_block_before_completion(
    origin: StreamingOrigin,
) -> None:
    authority = _authority(origin)
    count = _TRANSFER_BYTES // _UPLOAD_BLOCK_BYTES

    async with authority.open_http(
        _head("GET", origin.url(f"/gated?count={count}&size={_UPLOAD_BLOCK_BYTES}")),
        _empty_body(),
    ) as exchange:
        first = await anext(exchange.body)
        assert 0 < len(first) <= _BLOCK_BYTES
        assert not origin.release.is_set()
        origin.release.set()
        received = len(first)
        async for block in exchange.body:
            received += len(block)

    assert received == _TRANSFER_BYTES


@pytest.mark.anyio
async def test_sse_delivers_its_first_event_before_the_stream_completes(
    origin: StreamingOrigin,
) -> None:
    authority = _authority(origin)
    padding = 512 * 1024
    count = _TRANSFER_BYTES // padding

    async with authority.open_http(
        _head("GET", origin.url(f"/sse?count={count}&size={padding}")),
        _empty_body(),
    ) as exchange:
        first = await anext(exchange.body)
        assert b"event: first" in first
        assert not origin.release.is_set()
        origin.release.set()
        total = len(first)
        tail = b""
        async for block in exchange.body:
            total += len(block)
            tail = (tail + block)[-4096:]

    assert exchange.head.header_values("content-type") == ("text/event-stream",)
    assert total > _TRANSFER_BYTES
    assert b"event: last" in tail


@pytest.mark.anyio
async def test_a_redirect_is_returned_for_reauthorization_instead_of_followed(
    origin: StreamingOrigin,
) -> None:
    authority = _authority(origin)
    elsewhere = "https://uploads.example.test/object"

    async with authority.open_http(
        _head("GET", origin.url(f"/redirect?location={elsewhere}")),
        _empty_body(),
    ) as exchange:
        async for _ in exchange.body:
            pass

    assert exchange.head.status_code == 302
    assert exchange.head.header_values("location") == (elsewhere,)

    with pytest.raises(NetworkEgressDenied) as denial:
        async with _network_off().open_http(_head("GET", elsewhere), _empty_body()):
            pass

    [requested] = _requirements(denial.value)
    assert requested.object == _permission("uploads.example.test", 443).object
    assert requested.level is PermissionLevel.READ_WRITE


@pytest.mark.anyio
async def test_a_silent_origin_fails_within_the_idle_timeout(
    origin: StreamingOrigin,
) -> None:
    authority = endpoint_authority(
        rules=(_permission("0.0.0.0", origin.port),),
        policy=NetworkStreamPolicy(
            connect_timeout_seconds=5.0,
            idle_timeout_seconds=0.5,
            header_bytes=DEFAULT_NETWORK_STREAM_POLICY.header_bytes,
            queue_depth=DEFAULT_NETWORK_STREAM_POLICY.queue_depth,
        ),
    )

    with pytest.raises(Exception) as failure:
        async with authority.open_http(
            _head("GET", origin.url("/slow?seconds=2")), _empty_body()
        ):
            pass

    assert "timeout" in type(failure.value).__name__.lower()


@pytest.mark.anyio
async def test_a_cancelled_exchange_releases_its_upstream(
    origin: StreamingOrigin,
) -> None:
    authority = _authority(origin)
    count = _TRANSFER_BYTES // _UPLOAD_BLOCK_BYTES
    consumed = 0

    with anyio.move_on_after(1.0) as scope:
        async with authority.open_http(
            _head(
                "GET", origin.url(f"/gated?count={count}&size={_UPLOAD_BLOCK_BYTES}")
            ),
            _empty_body(),
        ) as exchange:
            async for block in exchange.body:
                consumed += len(block)

    assert scope.cancelled_caught
    assert 0 < consumed < _TRANSFER_BYTES
    origin.release.set()

    async with authority.open_http(
        _head("GET", origin.url("/hello")), _empty_body()
    ) as recovered:
        assert b"".join([block async for block in recovered.body]) == b"hello"


@pytest.mark.anyio
async def test_a_crashing_origin_surfaces_as_a_stream_failure(
    origin: StreamingOrigin,
) -> None:
    authority = _authority(origin)

    with pytest.raises(Exception) as failure:
        async with authority.open_http(
            _head("GET", origin.url("/crash?size=65536")), _empty_body()
        ) as exchange:
            async for _ in exchange.body:
                pass

    assert not isinstance(failure.value, NetworkEgressDenied)


@pytest.mark.anyio
async def test_a_tcp_stream_echoes_forty_mib_in_bounded_blocks() -> None:
    with EchoOrigin() as echo:
        authority = endpoint_authority(
            rules=(_permission("0.0.0.0", echo.port),),
        )
        destination = NetworkDestinationRequirement(
            host="0.0.0.0",
            port=echo.port,
        )
        block = block_payload(_UPLOAD_BLOCK_BYTES)
        rounds = _TRANSFER_BYTES // _UPLOAD_BLOCK_BYTES
        received = 0
        largest = 0

        async with authority.open_tcp(destination) as stream:

            async def _send(target: NetworkByteStream = stream) -> None:
                for _ in range(rounds):
                    await target.send(block)
                await target.send_eof()

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(_send)
                while received < rounds * _UPLOAD_BLOCK_BYTES:
                    echoed = await stream.receive()
                    if not echoed:
                        break
                    received += len(echoed)
                    largest = max(largest, len(echoed))

    assert received == _TRANSFER_BYTES
    assert largest <= _BLOCK_BYTES


@pytest.mark.anyio
async def test_tls_rides_opaquely_over_the_authorized_byte_stream(
    tmp_path: Path,
) -> None:
    """The authority carries the handshake it can neither read nor terminate."""

    with EchoOrigin(tls_root=tmp_path / "echo-tls") as echo:
        ca_cert_path = echo.ca_cert_path
        assert ca_cert_path is not None
        authority = endpoint_authority(
            rules=(_permission("0.0.0.0", echo.port),),
        )
        destination = NetworkDestinationRequirement(
            host="0.0.0.0",
            port=echo.port,
        )
        context = ssl.create_default_context(cafile=str(ca_cert_path))

        async with authority.open_tcp(destination) as stream:
            tls = await TLSStream.wrap(
                _AnyioBridge(stream),
                hostname="0.0.0.0",
                ssl_context=context,
                standard_compatible=False,
            )
            await tls.send(b"private-payload")
            assert await tls.receive() == b"private-payload"
            await tls.aclose()


@pytest.mark.anyio
async def test_open_tcp_denies_an_unpermitted_endpoint() -> None:
    with EchoOrigin() as echo:
        authority = _network_off()
        destination = NetworkDestinationRequirement(
            host="0.0.0.0",
            port=echo.port,
        )

        with pytest.raises(NetworkEgressDenied) as denial:
            async with authority.open_tcp(destination):
                pass

    [requested] = _requirements(denial.value)
    assert requested.object == _permission(destination.host, destination.port).object
    assert requested.level is PermissionLevel.READ_WRITE


@pytest.mark.anyio
async def test_open_tcp_refuses_a_connection_target_without_a_concrete_port() -> None:
    authority = endpoint_authority()

    with pytest.raises(ValueError, match="concrete port"):
        async with authority.open_tcp(
            NetworkDestinationRequirement(
                host="api.example.test",
            )
        ):
            pass


@pytest.mark.anyio
async def test_a_block_larger_than_the_policy_is_refused_before_it_is_sent() -> None:
    with EchoOrigin() as echo:
        authority = endpoint_authority(
            rules=(_permission("0.0.0.0", echo.port),),
        )
        destination = NetworkDestinationRequirement(
            host="0.0.0.0",
            port=echo.port,
        )

        async with authority.open_tcp(destination) as stream:
            with pytest.raises(ValueError, match="block"):
                await stream.send(block_payload(_BLOCK_BYTES + 1))


def test_an_empty_body_is_an_exhausted_iterator_and_never_none() -> None:
    empty = _empty_body()

    assert empty is not None
    assert isinstance(empty, AsyncIterator)


@pytest.mark.anyio
async def test_network_body_never_yields_more_than_one_block() -> None:
    blocks = [
        block async for block in network_body(block_payload(2500), block_bytes=1000)
    ]

    assert [len(block) for block in blocks] == [1000, 1000, 500]
    assert [block async for block in network_body(b"", block_bytes=1000)] == []


_PINNED_NAME = "pinned.invalid"
"""A name no resolver answers (RFC 6761), so only this test's resolver can."""

_EXTERNAL_BIND = str(ipaddress.IPv4Address(0))
"""The one address class that is external and still reaches this host.

An admitted name may not resolve into the Task's own network environment, so a
name-pinning case needs an origin outside it. The unspecified address is kept
external by the specification precisely because reaching this host through it is
a kernel behavior rather than a property of the address, and that behavior is
what makes such an origin available to a test at all.
"""

_ResolvedAddress = tuple[socket.AddressFamily, socket.SocketKind, int, str, object]


class _RecordingHandler(BaseHTTPRequestHandler):
    """Answer one route and remember the authority the request asked for."""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        server = self.server
        if not isinstance(server, _RecordingServer):
            raise TypeError(
                "test_network_egress.py:_RecordingHandler.do_GET: handler is bound "
                f"to an unexpected server; server_type={type(server).__name__}"
            )
        server.authorities.append(self.headers.get("Host", ""))
        payload = b"hello"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


class _RecordingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        bind: str,
        tls: ssl.SSLContext | None,
        ca_cert_path: Path | None,
    ) -> None:
        super().__init__((bind, 0), _RecordingHandler)
        self.authorities: list[str] = []
        self.ca_cert_path = ca_cert_path
        self.pinned_port = int(self.socket.getsockname()[1])
        if tls is not None:
            self.socket = tls.wrap_socket(self.socket, server_side=True)

    def url(self, host: str, route: str) -> str:
        scheme = "http" if self.ca_cert_path is None else "https"
        return f"{scheme}://{host}:{self.pinned_port}{route}"


@contextmanager
def _recording_origin(
    *,
    bind: str = "0.0.0.0",
    tls_root: Path | None = None,
    certificate_name: str = _PINNED_NAME,
) -> Iterator[_RecordingServer]:
    """One local origin that records the authority each request named.

    Under ``tls_root`` it presents a certificate a private authority issued for
    ``certificate_name`` alone, so a connection that reached it by address still
    had to present that name.
    """

    context: ssl.SSLContext | None = None
    ca_cert_path: Path | None = None
    if tls_root is not None:
        material = create_tls_material(tls_root, certificate_name)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(
            certfile=str(material.server_cert_path),
            keyfile=str(material.server_key_path),
        )
        ca_cert_path = material.ca_cert_path
    server = _RecordingServer(bind, context, ca_cert_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


def _resolver(answers: dict[str, tuple[str, ...]], calls: list[str]):
    """Stand in for the Host resolver, which is where a rebinding answer lives."""

    async def _resolve(
        host: str,
        port: int,
        **selectors: object,
    ) -> list[_ResolvedAddress]:
        del selectors
        calls.append(host)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
            for address in answers[host]
        ]

    return _resolve


def _require_ca(origin: _RecordingServer) -> str:
    ca_cert_path = origin.ca_cert_path
    if ca_cert_path is None:
        raise TypeError(
            "test_network_egress.py:_require_ca: this origin serves plain HTTP; "
            f"port={origin.pinned_port}"
        )
    return str(ca_cert_path)


@pytest.mark.anyio
async def test_an_admitted_name_reaches_the_address_the_authority_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The name the permission admitted still names the origin it reached.

    Nothing but this authority can turn `.invalid` into an address, so a
    response at all proves the connection used the address it resolved, and the
    origin's own record proves the name travelled with it.
    """

    calls: list[str] = []
    with _recording_origin(bind=_EXTERNAL_BIND) as origin:
        monkeypatch.setattr(
            anyio,
            "getaddrinfo",
            _resolver({_PINNED_NAME: (_EXTERNAL_BIND,)}, calls),
        )
        authority = endpoint_authority(
            rules=(_permission(_PINNED_NAME, origin.pinned_port),),
        )
        url = origin.url(_PINNED_NAME, "/hello")

        async with authority.open_http(_head("GET", url), _empty_body()) as exchange:
            body = b"".join([block async for block in exchange.body])

    assert body == b"hello"
    assert origin.authorities == [f"{_PINNED_NAME}:{origin.pinned_port}"]
    assert exchange.head.url == url


@pytest.mark.anyio
async def test_upstream_proxy_keeps_the_destination_name_for_tls_sni(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    with _recording_origin(
        tls_root=tmp_path / "proxy-tls",
        certificate_name=_PINNED_NAME,
    ) as origin:
        ca_cert_path = _require_ca(origin)
        monkeypatch.setattr(
            anyio,
            "getaddrinfo",
            _resolver({_PINNED_NAME: (_EXTERNAL_BIND,)}, calls),
        )
        async with http_connect_proxy(origin.pinned_port) as (proxy_port, requests):
            authority = endpoint_authority(
                rules=(_permission(_PINNED_NAME, origin.pinned_port),),
                task_environment={OPENSSL_CERTIFICATE_FILE_ENV_NAME: ca_cert_path},
                upstream_proxy=TaskEgressUpstreamProxy(
                    endpoint=f"http://127.0.0.1:{proxy_port}"
                ),
            )
            url = origin.url(_PINNED_NAME, "/hello")
            async with authority.open_http(
                _head("GET", url),
                _empty_body(),
            ) as exchange:
                body = b"".join([block async for block in exchange.body])

    assert body == b"hello"
    assert len(requests) == 1
    assert requests[0].startswith(
        f"CONNECT {_EXTERNAL_BIND}:{origin.pinned_port} HTTP/1.1\r\n".encode("ascii")
    )
    assert origin.authorities == [f"{_PINNED_NAME}:{origin.pinned_port}"]


@pytest.mark.anyio
async def test_a_name_that_rebinds_after_admission_never_reaches_the_new_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One exchange resolves once, so a later answer cannot become its address.

    The second answer is the credential oracle a rebinding attack aims for. It
    reaches nothing here: the open exchange already holds the address it
    authorized, and the next connection re-enters admission and is refused.
    """

    calls: list[str] = []
    answers = {_PINNED_NAME: (_EXTERNAL_BIND,)}
    with _recording_origin(bind=_EXTERNAL_BIND) as origin:
        resolve = _resolver(answers, calls)

        async def _rebinding(
            host: str,
            port: int,
            **selectors: object,
        ) -> list[_ResolvedAddress]:
            resolved = await resolve(host, port, **selectors)
            answers[_PINNED_NAME] = ("169.254.169.254",)
            return resolved

        monkeypatch.setattr(anyio, "getaddrinfo", _rebinding)
        authority = endpoint_authority(
            rules=(_permission(_PINNED_NAME, origin.pinned_port),),
        )
        url = origin.url(_PINNED_NAME, "/hello")

        async with authority.open_http(_head("GET", url), _empty_body()) as exchange:
            body = b"".join([block async for block in exchange.body])

        with pytest.raises(NetworkEgressDenied, match="unaddressable") as denial:
            async with authority.open_http(_head("GET", url), _empty_body()):
                pass

    assert body == b"hello"
    assert origin.authorities == [f"{_PINNED_NAME}:{origin.pinned_port}"]
    assert denial.value.refusal is None


@pytest.mark.anyio
async def test_a_name_resolving_into_the_link_local_class_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A permitted name pointing at the metadata service buys nothing.

    The class is decided on the resolved address, because a spelling cannot say
    where a name points.
    """

    calls: list[str] = []
    monkeypatch.setattr(
        anyio,
        "getaddrinfo",
        _resolver({_PINNED_NAME: ("169.254.169.254",)}, calls),
    )
    authority = endpoint_authority(rules=(_permission(_PINNED_NAME, 80),))

    with pytest.raises(NetworkEgressDenied, match="unaddressable") as denial:
        async with authority.open_http(
            _head("GET", f"http://{_PINNED_NAME}/hello"), _empty_body()
        ):
            pass

    assert denial.value.refusal is None


@pytest.mark.anyio
async def test_a_name_resolving_into_the_task_network_environment_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Task addresses its own environment by naming it, never through a name.

    The origin's empty record is the assertion that matters: an outside name
    that resolves inward is refused before any connection, so a Network
    permission never promotes an outside name to a loopback service.
    """

    calls: list[str] = []
    with _recording_origin() as origin:
        monkeypatch.setattr(
            anyio,
            "getaddrinfo",
            _resolver({_PINNED_NAME: ("127.0.0.1",)}, calls),
        )
        authority = endpoint_authority(
            rules=(_permission(_PINNED_NAME, origin.pinned_port),),
        )

        with pytest.raises(NetworkEgressDenied, match="admitted in") as denial:
            async with authority.open_tcp(
                NetworkDestinationRequirement(
                    host=_PINNED_NAME,
                    port=origin.pinned_port,
                )
            ):
                pass

    assert denial.value.refusal is None
    assert origin.authorities == []


@pytest.mark.anyio
async def test_a_task_local_name_is_reached_on_the_addresses_it_resolved() -> None:
    """The real resolver, and every address it answers with, stay usable.

    `localhost` answers with both families on a dual-stack Host while the origin
    listens on one of them, so an owner that kept only the first address would
    lose an endpoint that a resolver-driven connect reaches today.
    """

    with _recording_origin() as origin:
        authority = endpoint_authority(
            rules=(_permission("localhost", origin.pinned_port),),
        )
        url = origin.url("localhost", "/hello")

        async with authority.open_http(_head("GET", url), _empty_body()) as exchange:
            body = b"".join([block async for block in exchange.body])

    assert body == b"hello"
    assert origin.authorities == [f"localhost:{origin.pinned_port}"]


@pytest.mark.anyio
async def test_a_declared_task_anchor_validates_this_task_and_only_this_task(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The private authority a Task declared is the one its egress presents.

    The certificate names `pinned.invalid` and the connection dials an address,
    so this also states that the name travels into the handshake: verification
    against the address would fail on the certificate rather than on the anchor.
    """

    calls: list[str] = []
    with _recording_origin(
        bind=_EXTERNAL_BIND,
        tls_root=tmp_path / "origin-tls",
    ) as origin:
        monkeypatch.setattr(
            anyio,
            "getaddrinfo",
            _resolver({_PINNED_NAME: (_EXTERNAL_BIND,)}, calls),
        )
        # The Host's own environment declares the same anchor, and is still not
        # any Task's declaration.
        monkeypatch.setenv(OPENSSL_CERTIFICATE_FILE_ENV_NAME, _require_ca(origin))
        permissions = (_permission(_PINNED_NAME, origin.pinned_port),)
        declared: dict[str, str] = {
            OPENSSL_CERTIFICATE_FILE_ENV_NAME: _require_ca(origin)
        }
        task = endpoint_authority(
            rules=permissions,
            task_environment=declared,
        )
        other_task = endpoint_authority(rules=permissions)
        url = origin.url(_PINNED_NAME, "/hello")

        async with task.open_http(_head("GET", url), _empty_body()) as exchange:
            body = b"".join([block async for block in exchange.body])

        with pytest.raises(Exception) as untrusted:
            async with other_task.open_http(_head("GET", url), _empty_body()):
                pass

        # A later declaration reaches the next composed Task, not this one.
        declared[OPENSSL_CERTIFICATE_FILE_ENV_NAME] = str(tmp_path / "absent-ca.pem")
        async with task.open_http(_head("GET", url), _empty_body()) as again:
            repeated = b"".join([block async for block in again.body])

    assert body == b"hello"
    assert repeated == b"hello"
    assert "CERTIFICATE_VERIFY_FAILED" in str(untrusted.value)
    assert not isinstance(untrusted.value, NetworkEgressDenied)
    assert os.environ[OPENSSL_CERTIFICATE_FILE_ENV_NAME] == _require_ca(origin)


@pytest.mark.anyio
async def test_the_two_owners_never_read_each_other_s_trust_anchors(
    tmp_path: Path,
) -> None:
    """One private authority, two owners, and only the declaring one trusts it."""

    with _recording_origin(
        tls_root=tmp_path / "operator-tls",
        certificate_name="0.0.0.0",
    ) as origin:
        endpoint = NetworkDestinationRequirement(
            host="0.0.0.0",
            port=origin.pinned_port,
        )
        url = origin.url("0.0.0.0", "/hello")
        task = endpoint_authority(
            rules=(_permission("0.0.0.0", origin.pinned_port),),
            task_environment={OPENSSL_CERTIFICATE_FILE_ENV_NAME: _require_ca(origin)},
        )

        async with task.open_http(_head("GET", url), _empty_body()) as exchange:
            body = b"".join([block async for block in exchange.body])

        with pytest.raises(Exception) as operator_failure:
            async with HostConfiguredEgress(endpoint=endpoint).open_http(
                _head("GET", url), _empty_body()
            ):
                pass

    assert body == b"hello"
    assert "CERTIFICATE_VERIFY_FAILED" in str(operator_failure.value)
    assert not isinstance(operator_failure.value, NetworkEgressDenied)


def test_an_invalid_trust_anchor_fails_before_any_connection(tmp_path: Path) -> None:
    """The refusal names the variable, the path, and what the path must be."""

    missing = tmp_path / "absent-ca.pem"
    with pytest.raises(EnvironmentBoundaryError) as file_failure:
        endpoint_authority(
            task_environment={OPENSSL_CERTIFICATE_FILE_ENV_NAME: str(missing)},
        )
    with pytest.raises(EnvironmentBoundaryError) as directory_failure:
        endpoint_authority(
            task_environment={OUTBOUND_TLS_DIRECTORY_ENV_NAME: str(missing)},
        )

    assert OPENSSL_CERTIFICATE_FILE_ENV_NAME in str(file_failure.value)
    assert str(missing) in str(file_failure.value)
    assert "readable file" in str(file_failure.value)
    assert OUTBOUND_TLS_DIRECTORY_ENV_NAME in str(directory_failure.value)
    assert "readable directory" in str(directory_failure.value)


def _configured(origin: StreamingOrigin) -> HostConfiguredEgress:
    return HostConfiguredEgress(
        endpoint=NetworkDestinationRequirement(
            host="0.0.0.0",
            port=origin.port,
        )
    )


@pytest.mark.anyio
async def test_an_operator_configured_endpoint_streams_without_any_permission(
    origin: StreamingOrigin,
) -> None:
    """Network off refuses the Task owner; the configured owner has no such gate.

    No permission is supplied to either object. The Task owner refuses because
    network is off. The configured owner carries the endpoint it was closed for.
    """

    with pytest.raises(NetworkEgressDenied):
        async with _network_off().open_http(
            _head("GET", origin.url("/hello")), _empty_body()
        ):
            pass

    async with _configured(origin).open_http(
        _head("GET", origin.url("/hello")), _empty_body()
    ) as exchange:
        blocks = [block async for block in exchange.body]

    assert exchange.head.status_code == 200
    assert b"".join(blocks) == b"hello"


@pytest.mark.anyio
async def test_network_off_never_reaches_an_operator_configured_endpoint(
    origin: StreamingOrigin,
) -> None:
    """A Task with network off is still a mailbox's addressee."""

    disabled = endpoint_authority(
        rules=(_permission("0.0.0.0", origin.port, level=PermissionLevel.NONE),),
        network=False,
        approval=ApprovalPolicy.NEVER,
    )
    with pytest.raises(NetworkEgressDenied) as denial:
        async with disabled.open_http(
            _head("GET", origin.url("/hello")), _empty_body()
        ):
            pass
    assert isinstance(denial.value.refusal, DeniedPermissionRefusal)
    assert origin.upload_total == 0

    async with _configured(origin).open_http(
        _head("GET", origin.url("/hello")), _empty_body()
    ) as exchange:
        assert b"".join([block async for block in exchange.body]) == b"hello"


@pytest.mark.anyio
async def test_a_configured_egress_refuses_an_endpoint_no_configuration_named(
    origin: StreamingOrigin,
) -> None:
    """A caller cannot widen the destination space configuration closed.

    Nothing can be requested to undo it: an operator-closed endpoint is not a
    Task capability a permission grants.
    """

    egress = _configured(origin)
    elsewhere = NetworkDestinationRequirement(
        host="uploads.example.test",
        port=443,
    )

    with pytest.raises(NetworkEgressDenied) as denial:
        async with egress.open_tcp(elsewhere):
            pass
    assert denial.value.refusal is None

    with pytest.raises(NetworkEgressDenied) as http_denial:
        async with egress.open_http(
            _head("GET", "https://uploads.example.test/object"), _empty_body()
        ):
            pass
    assert http_denial.value.refusal is None
    assert origin.upload_total == 0


@pytest.mark.anyio
async def test_a_configured_egress_carries_a_tcp_stream_in_bounded_blocks() -> None:
    with EchoOrigin() as echo:
        destination = NetworkDestinationRequirement(
            host="0.0.0.0",
            port=echo.port,
        )
        egress = HostConfiguredEgress(endpoint=destination)

        async with egress.open_tcp(destination) as stream:
            await stream.send(b"configured-payload")
            assert await stream.receive() == b"configured-payload"
            with pytest.raises(ValueError, match="block"):
                await stream.send(block_payload(_BLOCK_BYTES + 1))


@pytest.mark.anyio
async def test_a_configured_egress_dials_the_literal_and_not_the_task_reading() -> None:
    """An operator's endpoint reaches the address they wrote, not the Task's.

    The echo origin listens on IPv4 alone, so `::1` is a literal nothing
    answers on. Both spellings are the same Task-facing candidate, so an owner
    that dialled the Task reading would land on the listener; dialling the
    literal cannot.
    """

    with EchoOrigin() as echo:
        configured = NetworkDestinationRequirement(
            host="::1",
            port=echo.port,
        )
        listening = NetworkDestinationRequirement(
            host="127.0.0.1",
            port=echo.port,
        )
        assert configured.matcher_candidate == listening.matcher_candidate

        egress = HostConfiguredEgress(endpoint=configured)
        with pytest.raises(OSError) as unreached:
            async with egress.open_tcp(configured) as unreachable:
                await unreachable.send(b"never sent")
        assert not isinstance(unreached.value, NetworkEgressDenied)

        with pytest.raises(NetworkEgressDenied) as denial:
            async with HostConfiguredEgress(endpoint=listening).open_tcp(configured):
                pass

    assert "127.0.0.1" in str(denial.value)
    assert "::1" in str(denial.value)
    assert denial.value.refusal is None


@pytest.mark.anyio
async def test_the_host_s_own_trust_configuration_reaches_only_its_own_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The Host network environment matches the machine, for the Host's owner.

    An operator behind a TLS-inspecting gateway states one anchor for this
    machine and the operator-configured connection keeps working. The same
    statement is not a Task declaration, so a Task that declared nothing still
    validates against the packaged public bundle.
    """

    with _recording_origin(
        tls_root=tmp_path / "host-tls",
        certificate_name="0.0.0.0",
    ) as origin:
        monkeypatch.setenv(OPENSSL_CERTIFICATE_FILE_ENV_NAME, _require_ca(origin))
        endpoint = NetworkDestinationRequirement(
            host="0.0.0.0",
            port=origin.pinned_port,
        )
        url = origin.url("0.0.0.0", "/hello")

        async with HostConfiguredEgress(endpoint=endpoint).open_http(
            _head("GET", url), _empty_body()
        ) as exchange:
            operator_body = b"".join([block async for block in exchange.body])

        task = endpoint_authority(
            rules=(_permission("0.0.0.0", origin.pinned_port),),
        )
        with pytest.raises(Exception) as run_failure:
            async with task.open_http(_head("GET", url), _empty_body()):
                pass

    assert operator_body == b"hello"
    assert "CERTIFICATE_VERIFY_FAILED" in str(run_failure.value)
    assert not isinstance(run_failure.value, NetworkEgressDenied)


@pytest.mark.anyio
async def test_the_host_s_own_proxy_routes_only_its_own_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One proxy declared for this machine, and one owner that honours it.

    The two origins are the assertion: the operator-configured exchange is seen
    by the proxy and never by the endpoint, and the Task's exchange is seen by
    the endpoint and never by the proxy.
    """

    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    with _recording_origin() as proxy, _recording_origin() as origin:
        monkeypatch.setenv("HTTP_PROXY", f"http://0.0.0.0:{proxy.pinned_port}")
        endpoint = NetworkDestinationRequirement(
            host="0.0.0.0",
            port=origin.pinned_port,
        )
        url = origin.url("0.0.0.0", "/hello")

        async with HostConfiguredEgress(endpoint=endpoint).open_http(
            _head("GET", url), _empty_body()
        ) as exchange:
            operator_body = b"".join([block async for block in exchange.body])

        task = endpoint_authority(
            rules=(_permission("0.0.0.0", origin.pinned_port),),
        )
        async with task.open_http(_head("GET", url), _empty_body()) as task_exchange:
            task_body = b"".join([block async for block in task_exchange.body])

    assert operator_body == b"hello"
    assert task_body == b"hello"
    assert proxy.authorities == [f"0.0.0.0:{origin.pinned_port}"]
    assert origin.authorities == [f"0.0.0.0:{origin.pinned_port}"]


@pytest.mark.anyio
async def test_network_off_stops_the_next_connection_on_an_existing_authority() -> None:
    """A stored NONE does not stop a live authority; turning network off does."""

    with ResetThenServeOrigin(resets_before_success=0) as origin:
        allowed = _permission(origin.host, origin.port)
        admission = EndpointPolicyAdmission((allowed,))
        authority = TaskEgressAuthority(
            admission=admission,
            instance_id=allowed.object.instance_id,
        )
        async with authority.open_http(
            _head("GET", origin.url), _empty_body()
        ) as response:
            assert response.head.status_code == 200
            assert b"served after retry" in b"".join(
                [block async for block in response.body]
            )
        admission.set_rules(
            (
                allowed,
                allowed.model_copy(
                    update={"id": "current-none", "level": PermissionLevel.NONE}
                ),
            )
        )
        async with authority.open_http(
            _head("GET", origin.url), _empty_body()
        ) as response:
            assert response.head.status_code == 200
        connected = origin.connection_count
        admission.set_policy(network=False, approval=ApprovalPolicy.NEVER)
        with pytest.raises(NetworkEgressDenied) as refused:
            async with authority.open_http(_head("GET", origin.url), _empty_body()):
                pass
        assert isinstance(refused.value.refusal, DeniedPermissionRefusal)
        assert origin.connection_count == connected
