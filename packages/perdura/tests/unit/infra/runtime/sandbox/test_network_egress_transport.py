"""The confined-process bridge carries streams, not envelopes.

These cases run the real Unix bridge against a real origin: the frames a
confined native process would exchange, the Host authority that admits them,
and no whole body anywhere between the two.
"""

from __future__ import annotations

import asyncio
import base64
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from helpers.scripted_mail_servers import create_tls_material
from helpers.streaming_origin import EchoOrigin, StreamingOrigin, block_payload
from helpers.web_request_execution import web_request_execution
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkDestinationRequirement,
    NetworkHttpRequestHead,
    NetworkStreamPolicy,
    TaskEgressUpstreamProxy,
    TaskSessionControlledEgressRoute,
    TaskSessionNetworkRoutes,
    network_body,
)
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.runtime.sandbox.network_egress import (
    TaskEgressAuthority,
    TaskSessionEgressRouter,
)
from perdura.infra.runtime.sandbox.network_egress_transport import (
    UnixEgressClient,
    UnixEgressServer,
)
from perdura.infra.runtime.sandbox.temp_root import (
    allocate_sandbox_socket_path,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId, MessageId

_POLICY = DEFAULT_NETWORK_STREAM_POLICY
_BLOCK_BYTES = _POLICY.block_bytes
_TRANSFER_BYTES = 40 * 1024 * 1024
_STEP_BYTES = 4 * 1024 * 1024


_INSTANCE = InstanceId("bridge-instance")
_OWNER = ContextId("bridge-context")


def _grants(host: str, port: int) -> tuple[PermissionRequirement, ...]:
    return tuple(
        network_endpoint_requirement(
            NetworkDestinationRequirement(host=host, port=port),
            instance_id=_INSTANCE,
            namespace=NetworkNamespace.TASK,
            level=PermissionLevel.READ_WRITE,
        )
        for scheme in ("http", "https", "tcp", "udp")
    )


class _CurrentLineage:
    def __init__(
        self,
        grants: tuple[PermissionRequirement, ...],
        *,
        network: bool = True,
        approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    ):
        self.value = ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=_OWNER,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Bridge",
                    instructions="",
                    declarations=ContextDeclarations(
                        permissions=PermissionConfiguration(
                            rules=tuple(
                                ObjectPermissionRule(
                                    id=f"grant-{index}",
                                    object=item.object,
                                    level=item.level,
                                    lifetime=PermissionRuleLifetime.CONTINUING,
                                    owner_context_id=_OWNER,
                                    provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                                )
                                for index, item in enumerate(grants)
                            )
                        )
                    ),
                ),
            ),
            network=network,
            approval=approval,
        )

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        assert context_id == _OWNER
        return self.value


class _Admission:
    def __init__(
        self,
        grants: tuple[PermissionRequirement, ...],
        *,
        network: bool = True,
        approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    ):
        self.live = ContextLivePermissions(
            _OWNER, _CurrentLineage(grants, network=network, approval=approval)
        )

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> None:
        decision = await self.live.resolve(requirements, ownership=ownership)
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionRequiredError(
                requirements=decision.missing,
                request_message_ids=tuple(
                    MessageId(f"retained-card-{index}")
                    for index, _ in enumerate(decision.missing)
                ),
            )


def _authority(
    *,
    grants: tuple[PermissionRequirement, ...] = (),
    upstream_proxy: TaskEgressUpstreamProxy | None = None,
    network: bool = True,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    isolation_released: bool = False,
    policy: NetworkStreamPolicy = DEFAULT_NETWORK_STREAM_POLICY,
) -> TaskEgressAuthority:
    return TaskEgressAuthority(
        admission=_Admission(grants, network=network, approval=approval),
        instance_id=_INSTANCE,
        upstream_proxy=upstream_proxy,
        isolation_released=isolation_released,
        policy=policy,
    )


def _empty_body() -> AsyncIterator[bytes]:
    return network_body(b"", block_bytes=_BLOCK_BYTES)


@asynccontextmanager
async def _connect_proxy(
    origin_port: int,
    *,
    accept: bool = True,
) -> AsyncIterator[tuple[int, list[bytes]]]:
    requests: list[bytes] = []

    async def _copy(
        source: asyncio.StreamReader,
        destination: asyncio.StreamWriter,
    ) -> None:
        while chunk := await source.read(64 * 1024):
            destination.write(chunk)
            await destination.drain()

    async def serve(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        request = await reader.readuntil(b"\r\n\r\n")
        requests.append(request)
        if not request.startswith(b"CONNECT "):
            writer.close()
            await writer.wait_closed()
            return
        if not accept:
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            return
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        origin_reader, origin_writer = await asyncio.open_connection(
            "127.0.0.1", origin_port
        )
        pumps = (
            asyncio.create_task(_copy(reader, origin_writer)),
            asyncio.create_task(_copy(origin_reader, writer)),
        )
        _done, pending = await asyncio.wait(
            pumps,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        origin_writer.close()
        await origin_writer.wait_closed()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    sockets = server.sockets
    if sockets is None or len(sockets) != 1:
        server.close()
        await server.wait_closed()
        raise AssertionError(f"expected one proxy socket; got={sockets!r}")
    port = int(sockets[0].getsockname()[1])
    try:
        yield port, requests
    finally:
        server.close()
        await server.wait_closed()


@pytest.fixture
def origin() -> Iterator[StreamingOrigin]:
    with StreamingOrigin() as running:
        yield running


class _Bridge:
    def __init__(self, server: UnixEgressServer, client: UnixEgressClient) -> None:
        self.server = server
        self.client = client


class _UdpEcho(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if not isinstance(transport, asyncio.DatagramTransport):
            raise TypeError(type(transport).__name__)
        self._transport = transport

    def datagram_received(
        self,
        data: bytes,
        # Type-boundary rationale: matches asyncio.DatagramProtocol's own
        # stdlib stub exactly, both in type (`tuple[str | Any, int]`) and
        # parameter name (`addr`, keyword-usable), so this override is
        # genuinely substitutable for the base method asyncio dispatches
        # through, rather than a narrower signature that only looks compatible.
        addr: tuple[str | Any, int],
    ) -> None:
        transport = self._transport
        if transport is None:
            raise RuntimeError("UDP echo transport is not ready")
        transport.sendto(b"echo:" + data, addr)


async def _bridge(tmp_path: Path, authority: TaskEgressAuthority) -> _Bridge:
    # A Unix address is bounded at roughly a hundred bytes, and a per-worker
    # pytest temporary directory already spends most of them. Production binds
    # under the sandbox temporary root for exactly this reason, so the bridge
    # does too, and the test's own directory keeps only the identity.
    del tmp_path
    socket_path = allocate_sandbox_socket_path("perdura-eg")
    server = UnixEgressServer(path=socket_path, authority=authority)
    await server.start()
    return _Bridge(
        server,
        UnixEgressClient(socket_path=socket_path, policy=authority.policy),
    )


@pytest.mark.anyio
async def test_a_confined_process_reaches_a_permitted_origin(
    tmp_path: Path,
    origin: StreamingOrigin,
) -> None:
    authority = _authority(grants=_grants("0.0.0.0", origin.port))
    bridge = await _bridge(tmp_path, authority)
    try:
        async with bridge.client.open_http(
            NetworkHttpRequestHead(method="GET", url=origin.url("/hello")),
            _empty_body(),
        ) as exchange:
            body = b"".join([block async for block in exchange.body])
        assert exchange.head.status_code == 200
        assert body == b"hello"
    finally:
        await bridge.server.close()


@pytest.mark.anyio
async def test_a_denial_crosses_the_bridge_with_its_exact_permission(
    tmp_path: Path,
    origin: StreamingOrigin,
) -> None:
    # The endpoint names a port that is live on this machine under a host that
    # is not the Task's own network environment. Network off refuses that
    # leaving before DNS, and approval never posts no card.
    bridge = await _bridge(
        tmp_path,
        _authority(
            network=False,
            approval=ApprovalPolicy.NEVER,
        ),
    )
    try:
        with pytest.raises(NetworkEgressDenied) as denial:
            async with bridge.client.open_http(
                NetworkHttpRequestHead(
                    method="POST",
                    url=f"http://denied.example.invalid:{origin.port}/upload",
                ),
                _empty_body(),
            ):
                pass
    finally:
        await bridge.server.close()

    assert denial.value.refusal is not None
    assert denial.value.refusal.kind.value == "denied"
    [requested] = denial.value.refusal.requirements
    assert requested.object.host == "denied.example.invalid"
    assert requested.object.port == origin.port
    assert origin.upload_total == 0


@pytest.mark.anyio
async def test_forty_mib_crosses_the_bridge_in_each_direction(
    tmp_path: Path,
    origin: StreamingOrigin,
) -> None:
    """Both directions exceed every deleted ceiling and none is compared."""

    authority = _authority(grants=_grants("0.0.0.0", origin.port))
    bridge = await _bridge(tmp_path, authority)
    steps = _TRANSFER_BYTES // _STEP_BYTES

    async def upload() -> AsyncIterator[bytes]:
        block = block_payload(_STEP_BYTES)
        for _ in range(steps):
            yield block

    try:
        async with bridge.client.open_http(
            NetworkHttpRequestHead(method="POST", url=origin.url("/upload")),
            upload(),
        ) as exchange:
            body = b"".join([block async for block in exchange.body])
        assert origin.upload_total == _TRANSFER_BYTES
        assert b'"received": 41943040' in body

        received = 0
        largest = 0
        blocks = _TRANSFER_BYTES // _STEP_BYTES
        async with bridge.client.open_http(
            NetworkHttpRequestHead(
                method="GET",
                url=origin.url(f"/blocks?count={blocks}&size={_STEP_BYTES}"),
            ),
            _empty_body(),
        ) as download:
            async for block in download.body:
                received += len(block)
                largest = max(largest, len(block))
        assert received == _TRANSFER_BYTES
        assert largest <= _BLOCK_BYTES
    finally:
        await bridge.server.close()


@pytest.mark.anyio
async def test_the_bridge_delivers_a_first_sse_event_before_completion(
    tmp_path: Path,
    origin: StreamingOrigin,
) -> None:
    authority = _authority(grants=_grants("0.0.0.0", origin.port))
    bridge = await _bridge(tmp_path, authority)
    padding = 512 * 1024
    count = _TRANSFER_BYTES // padding
    try:
        async with bridge.client.open_http(
            NetworkHttpRequestHead(
                method="GET",
                url=origin.url(f"/sse?count={count}&size={padding}"),
            ),
            _empty_body(),
        ) as exchange:
            first = await anext(exchange.body)
            assert b"event: first" in first
            assert not origin.release.is_set()
            origin.release.set()
            total = len(first)
            async for block in exchange.body:
                total += len(block)
        assert exchange.head.header_values("content-type") == ("text/event-stream",)
        assert total > _TRANSFER_BYTES
    finally:
        await bridge.server.close()


@pytest.mark.anyio
async def test_an_opaque_tcp_stream_crosses_the_bridge(tmp_path: Path) -> None:
    with EchoOrigin() as echo:
        authority = _authority(
            grants=_grants("0.0.0.0", echo.port),
        )
        bridge = await _bridge(tmp_path, authority)
        destination = NetworkDestinationRequirement(
            host="0.0.0.0",
            port=echo.port,
        )
        block = block_payload(_STEP_BYTES)
        rounds = _TRANSFER_BYTES // _STEP_BYTES
        received = 0
        largest = 0
        try:
            async with bridge.client.open_tcp(destination) as stream:

                async def _send() -> None:
                    for _ in range(rounds):
                        await stream.send(block)
                    await stream.send_eof()

                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(_send)
                    while received < _TRANSFER_BYTES:
                        echoed = await stream.receive()
                        if not echoed:
                            break
                        received += len(echoed)
                        largest = max(largest, len(echoed))
        finally:
            await bridge.server.close()

    assert received == _TRANSFER_BYTES
    assert largest <= _BLOCK_BYTES


@pytest.mark.anyio
async def test_an_authorized_tcp_stream_uses_the_pinned_target_in_an_upstream_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host in ("pinned.example.test", b"pinned.example.test"):
            return original("203.0.113.1", port, *args, **kwargs)
        return original(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with EchoOrigin() as echo:
        async with _connect_proxy(echo.port) as (proxy_port, requests):
            destination = NetworkDestinationRequirement(
                host="pinned.example.test",
                port=echo.port,
            )
            authority = _authority(
                grants=_grants(destination.host, echo.port),
                upstream_proxy=TaskEgressUpstreamProxy(
                    endpoint=f"http://127.0.0.1:{proxy_port}"
                ),
            )
            bridge = await _bridge(tmp_path, authority)
            try:
                async with bridge.client.open_tcp(destination) as stream:
                    await stream.send(b"through-proxy")
                    assert await stream.receive() == b"through-proxy"
            finally:
                await bridge.server.close()

        assert len(requests) == 1
        assert requests[0].startswith(
            f"CONNECT 203.0.113.1:{echo.port} HTTP/1.1\r\n".encode("ascii")
        )


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["tcp", "http", "web"])
async def test_proxy_resolves_a_target_unavailable_to_local_dns(
    tmp_path: Path, transport: str
) -> None:
    with StreamingOrigin() as origin:
        async with _connect_proxy(origin.port) as (proxy_port, requests):
            destination = NetworkDestinationRequirement(
                host="proxy-only.invalid", port=origin.port
            )
            bridge = await _bridge(
                tmp_path,
                _authority(
                    grants=_grants(destination.host, origin.port),
                    isolation_released=True,
                    upstream_proxy=TaskEgressUpstreamProxy(
                        endpoint=f"http://127.0.0.1:{proxy_port}"
                    ),
                ),
            )
            try:
                if transport == "tcp":
                    async with bridge.client.open_tcp(destination) as stream:
                        await stream.send(
                            f"GET /hello HTTP/1.1\r\nHost: {destination.host}\r\nConnection: close\r\n\r\n".encode()
                        )
                        response = bytearray()
                        while chunk := await stream.receive():
                            response.extend(chunk)
                        assert bytes(response).endswith(b"hello")
                elif transport == "web":
                    async with web_request_execution(
                        tmp_path / "web",
                        {
                            "method": "GET",
                            "url": f"http://{destination.host}:{origin.port}/hello",
                        },
                        isolation_released=True,
                        upstream_proxy=TaskEgressUpstreamProxy(
                            endpoint=f"http://127.0.0.1:{proxy_port}"
                        ),
                    ) as peer:
                        snapshot = await peer.result()
                        assert isinstance(snapshot, dict)
                        assert snapshot["status_code"] == 200
                else:
                    async with bridge.client.open_http(
                        NetworkHttpRequestHead(
                            method="GET",
                            url=f"http://{destination.host}:{origin.port}/hello",
                        ),
                        _empty_body(),
                    ) as exchange:
                        assert exchange.head.status_code == 200
                        assert (
                            b"".join([block async for block in exchange.body])
                            == b"hello"
                        )
            finally:
                await bridge.server.close()
        assert len(requests) == 1
        assert requests[0].startswith(
            f"CONNECT {destination.host}:{origin.port} HTTP/1.1\r\n".encode()
        )


@pytest.mark.anyio
@pytest.mark.parametrize("hostname", ["proxy-only.invalid", "wrong-name.invalid"])
async def test_proxy_tls_keeps_the_original_host_and_certificate_identity(
    tmp_path: Path, hostname: str
) -> None:
    material = create_tls_material(tmp_path / "tls", "proxy-only.invalid")
    context = material.server_context()
    server_names: list[str | None] = []
    context.set_servername_callback(
        lambda _socket, name, _context: server_names.append(name)
    )
    origin_requests: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            origin_requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
    assert server.sockets is not None
    origin_port = int(server.sockets[0].getsockname()[1])
    try:
        async with _connect_proxy(origin_port) as (proxy_port, requests):
            authority = TaskEgressAuthority(
                admission=_Admission(_grants(hostname, origin_port)),
                instance_id=_INSTANCE,
                isolation_released=True,
                task_environment={"SSL_CERT_FILE": str(material.ca_cert_path)},
                upstream_proxy=TaskEgressUpstreamProxy(
                    endpoint=f"http://127.0.0.1:{proxy_port}"
                ),
            )
            bridge = await _bridge(tmp_path, authority)
            head = NetworkHttpRequestHead(
                method="GET", url=f"https://{hostname}:{origin_port}/"
            )
            try:
                if hostname == "wrong-name.invalid":
                    with pytest.raises(OSError):
                        async with bridge.client.open_http(head, _empty_body()):
                            pass
                else:
                    async with bridge.client.open_http(head, _empty_body()) as exchange:
                        assert exchange.head.status_code == 200
                        assert (
                            b"".join([block async for block in exchange.body])
                            == b"hello"
                        )
                    assert (
                        f"Host: {hostname}:{origin_port}".lower().encode()
                        in origin_requests[0].lower()
                    )
            finally:
                await bridge.server.close()
            assert requests[0].startswith(
                f"CONNECT {hostname}:{origin_port} HTTP/1.1\r\n".encode()
            )
        assert server_names == [hostname]
        assert len(origin_requests) == (0 if hostname == "wrong-name.invalid" else 1)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.anyio
async def test_constrained_proxy_refuses_a_name_resolving_into_link_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host in ("blocked.example.test", b"blocked.example.test"):
            return original("169.254.169.254", port, *args, **kwargs)
        return original(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    async with _connect_proxy(1) as (proxy_port, requests):
        destination = NetworkDestinationRequirement(
            host="blocked.example.test", port=443
        )
        bridge = await _bridge(
            tmp_path,
            _authority(
                grants=_grants(destination.host, 443),
                upstream_proxy=TaskEgressUpstreamProxy(
                    endpoint=f"http://127.0.0.1:{proxy_port}"
                ),
            ),
        )
        try:
            with pytest.raises(NetworkEgressDenied):
                async with bridge.client.open_tcp(destination):
                    pass
        finally:
            await bridge.server.close()
        assert requests == []


@pytest.mark.anyio
async def test_a_denied_tcp_endpoint_never_opens_the_upstream_proxy(
    tmp_path: Path,
) -> None:
    with EchoOrigin() as echo:
        async with _connect_proxy(echo.port) as (proxy_port, requests):
            destination = NetworkDestinationRequirement(
                host="203.0.113.1",
                port=echo.port,
            )
            bridge = await _bridge(
                tmp_path,
                _authority(
                    network=False,
                    approval=ApprovalPolicy.NEVER,
                    upstream_proxy=TaskEgressUpstreamProxy(
                        endpoint=f"http://127.0.0.1:{proxy_port}"
                    ),
                ),
            )
            try:
                with pytest.raises(NetworkEgressDenied):
                    async with bridge.client.open_tcp(destination):
                        pass
            finally:
                await bridge.server.close()

        assert requests == []


@pytest.mark.anyio
@pytest.mark.parametrize("isolation_released", [False, True])
async def test_a_proxy_refusal_never_falls_back_to_the_final_destination(
    tmp_path: Path, isolation_released: bool
) -> None:
    with EchoOrigin() as echo:
        async with _connect_proxy(echo.port, accept=False) as (proxy_port, requests):
            destination = NetworkDestinationRequirement(
                host="203.0.113.1",
                port=echo.port,
            )
            authority = _authority(
                grants=_grants(destination.host, echo.port),
                isolation_released=isolation_released,
                upstream_proxy=TaskEgressUpstreamProxy(
                    endpoint=f"http://127.0.0.1:{proxy_port}"
                ),
            )
            bridge = await _bridge(tmp_path, authority)
            try:
                with pytest.raises(OSError, match="proxy refused CONNECT"):
                    async with bridge.client.open_tcp(destination):
                        pass
            finally:
                await bridge.server.close()

        assert len(requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("controlled", [False, True])
async def test_released_internal_routes_bypass_the_upstream_proxy(
    tmp_path: Path, controlled: bool
) -> None:
    with EchoOrigin() as echo:
        async with _connect_proxy(echo.port, accept=False) as (proxy_port, requests):
            destination = NetworkDestinationRequirement(
                host="controlled.invalid" if controlled else "localhost", port=echo.port
            )
            authority = _authority(
                grants=_grants(destination.host, echo.port),
                isolation_released=True,
                upstream_proxy=TaskEgressUpstreamProxy(
                    endpoint=f"http://127.0.0.1:{proxy_port}"
                ),
            )
            routes = TaskSessionNetworkRoutes(
                controlled=(
                    TaskSessionControlledEgressRoute(
                        task_destination=destination,
                        host_source=NetworkDestinationRequirement(
                            host="127.0.0.1", port=echo.port
                        ),
                    ),
                )
                if controlled
                else (),
            )
            router = TaskSessionEgressRouter(task_egress=authority, routes=routes)
            async with router.open_tcp(destination) as stream:
                await stream.send(b"internal")
                assert await stream.receive() == b"internal"
            assert requests == []


@pytest.mark.anyio
async def test_udp_datagrams_cross_the_same_endpoint_bridge(tmp_path: Path) -> None:
    loop = asyncio.get_running_loop()
    transport, _protocol = await loop.create_datagram_endpoint(
        _UdpEcho,
        local_addr=("0.0.0.0", 0),
    )
    port = int(transport.get_extra_info("sockname")[1])
    destination = NetworkDestinationRequirement(host="0.0.0.0", port=port)
    authority = _authority(
        grants=_grants(destination.host, port),
    )
    bridge = await _bridge(tmp_path, authority)
    try:
        async with bridge.client.open_udp(destination) as datagrams:
            await datagrams.send(b"payload")
            response = await datagrams.receive()
    finally:
        await bridge.server.close()
        transport.close()

    assert response == b"echo:payload"


@pytest.mark.anyio
async def test_an_unpermitted_tcp_endpoint_is_refused_before_connect(
    tmp_path: Path,
) -> None:
    with EchoOrigin() as echo:
        bridge = await _bridge(
            tmp_path,
            _authority(
                network=False,
                approval=ApprovalPolicy.NEVER,
            ),
        )
        destination = NetworkDestinationRequirement(
            host="denied.example.invalid",
            port=echo.port,
        )
        try:
            with pytest.raises(NetworkEgressDenied) as denial:
                async with bridge.client.open_tcp(destination):
                    pass
        finally:
            await bridge.server.close()

    assert denial.value.refusal is not None
    assert denial.value.refusal.kind.value == "denied"
    [requested] = denial.value.refusal.requirements
    assert requested.object.host == destination.host
    assert requested.object.port == destination.port


@pytest.mark.anyio
async def test_a_task_local_endpoint_crosses_the_bridge_without_a_permission(
    tmp_path: Path,
) -> None:
    """A Task's own network environment is not a policy event on the bridge."""

    with EchoOrigin() as echo:
        bridge = await _bridge(tmp_path, _authority())
        destination = NetworkDestinationRequirement(
            host="localhost",
            port=echo.port,
        )
        try:
            async with bridge.client.open_tcp(destination) as stream:
                await stream.send(b"task-internal")
                assert await stream.receive() == b"task-internal"
        finally:
            await bridge.server.close()


@pytest.mark.anyio
async def test_a_block_larger_than_the_policy_never_becomes_a_frame(
    tmp_path: Path,
) -> None:
    with EchoOrigin() as echo:
        authority = _authority(
            grants=_grants("0.0.0.0", echo.port),
        )
        bridge = await _bridge(tmp_path, authority)
        destination = NetworkDestinationRequirement(
            host="0.0.0.0",
            port=echo.port,
        )
        try:
            async with bridge.client.open_tcp(destination) as stream:
                with pytest.raises(ValueError, match="block"):
                    await stream.send(block_payload(_BLOCK_BYTES + 1))
        finally:
            await bridge.server.close()


@pytest.mark.anyio
async def test_a_crashing_origin_reaches_the_confined_process_as_a_failure(
    tmp_path: Path,
    origin: StreamingOrigin,
) -> None:
    authority = _authority(grants=_grants("0.0.0.0", origin.port))
    bridge = await _bridge(tmp_path, authority)
    try:
        with pytest.raises(Exception) as failure:
            async with bridge.client.open_http(
                NetworkHttpRequestHead(
                    method="GET", url=origin.url("/crash?size=65536")
                ),
                _empty_body(),
            ) as exchange:
                async for _ in exchange.body:
                    pass
    finally:
        await bridge.server.close()

    assert not isinstance(failure.value, NetworkEgressDenied)


@pytest.mark.anyio
async def test_a_closed_server_refuses_a_new_stream(tmp_path: Path) -> None:
    bridge = await _bridge(tmp_path, _authority())
    await bridge.server.close()

    with pytest.raises((ConnectionError, FileNotFoundError, asyncio.TimeoutError)):
        async with bridge.client.open_http(
            NetworkHttpRequestHead(method="GET", url="http://api.example.test/v1"),
            _empty_body(),
        ):
            pass


@pytest.mark.anyio
async def test_a_confined_process_closing_a_tcp_stream_without_eof_ends_cleanly(
    tmp_path: Path,
) -> None:
    """Exiting `open_tcp` without an explicit `send_eof` is the ordinary shape
    of a short-lived relay (the mail proxy's `_carry` never calls `send_eof`),
    not a protocol violation the Host side needs to report back."""

    with EchoOrigin() as echo:
        authority = _authority(
            grants=_grants("0.0.0.0", echo.port),
        )
        bridge = await _bridge(tmp_path, authority)
        destination = NetworkDestinationRequirement(host="0.0.0.0", port=echo.port)

        loop = asyncio.get_running_loop()
        unhandled: list[BaseException] = []
        loop.set_exception_handler(
            lambda _loop, context: unhandled.append(
                context.get("exception") or RuntimeError(context["message"])
            )
        )
        try:
            async with bridge.client.open_tcp(destination) as stream:
                await stream.send(b"ping")
                assert await stream.receive() == b"ping"
            # Give the Host-side handler task a turn to run to completion.
            await asyncio.sleep(0.05)
        finally:
            loop.set_exception_handler(None)
            await bridge.server.close()

    assert unhandled == []


@asynccontextmanager
async def _socks5_proxy(
    origin_port: int,
    *,
    credentials: tuple[str, str] | None = None,
) -> AsyncIterator[tuple[int, list[dict[str, Any]]]]:
    """A fake SOCKS5 proxy that records what it was asked and tunnels to one origin."""

    seen: list[dict[str, Any]] = []

    async def _copy(
        source: asyncio.StreamReader, destination: asyncio.StreamWriter
    ) -> None:
        while chunk := await source.read(64 * 1024):
            destination.write(chunk)
            await destination.drain()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        entry: dict[str, Any] = {"auth": None}
        seen.append(entry)
        try:
            _, count = await reader.readexactly(2)
            methods = await reader.readexactly(count)
            if credentials is not None:
                if 2 not in methods:
                    writer.write(b"\x05\xff")
                    await writer.drain()
                    return
                writer.write(b"\x05\x02")
                await writer.drain()
                await reader.readexactly(1)
                user = await reader.readexactly((await reader.readexactly(1))[0])
                secret = await reader.readexactly((await reader.readexactly(1))[0])
                entry["auth"] = (user.decode(), secret.decode())
                if entry["auth"] != credentials:
                    writer.write(b"\x01\x01")
                    await writer.drain()
                    return
                writer.write(b"\x01\x00")
            else:
                writer.write(b"\x05\x00")
            await writer.drain()
            _, _, _, atyp = await reader.readexactly(4)
            if atyp == 3:
                host = (
                    await reader.readexactly((await reader.readexactly(1))[0])
                ).decode()
            elif atyp == 1:
                host = socket.inet_ntoa(await reader.readexactly(4))
            else:
                host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
            port = int.from_bytes(await reader.readexactly(2), "big")
            entry.update(atyp=atyp, host=host, port=port)
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()
            origin_reader, origin_writer = await asyncio.open_connection(
                "127.0.0.1", origin_port
            )
            pumps = (
                asyncio.create_task(_copy(reader, origin_writer)),
                asyncio.create_task(_copy(origin_reader, writer)),
            )
            _done, pending = await asyncio.wait(
                pumps, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            origin_writer.close()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    try:
        yield port, seen
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["tcp", "http", "web"])
@pytest.mark.parametrize("scheme", ["socks5h", "socks5"])
async def test_a_task_reaches_an_origin_only_through_a_socks5_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
    scheme: str,
) -> None:
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host in ("pinned.example.test", b"pinned.example.test"):
            return original("203.0.113.1", port, *args, **kwargs)
        return original(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with StreamingOrigin() as origin:
        async with _socks5_proxy(origin.port) as (proxy_port, seen):
            destination = NetworkDestinationRequirement(
                host="pinned.example.test"
                if scheme == "socks5"
                else "proxy-only.invalid",
                port=origin.port,
            )
            proxy = TaskEgressUpstreamProxy(
                endpoint=f"{scheme}://127.0.0.1:{proxy_port}"
            )
            bridge = await _bridge(
                tmp_path,
                _authority(
                    grants=_grants(destination.host, origin.port),
                    isolation_released=True,
                    upstream_proxy=proxy,
                ),
            )
            try:
                if transport == "tcp":
                    async with bridge.client.open_tcp(destination) as stream:
                        await stream.send(
                            f"GET /hello HTTP/1.1\r\nHost: {destination.host}\r\nConnection: close\r\n\r\n".encode()
                        )
                        response = bytearray()
                        while chunk := await stream.receive():
                            response.extend(chunk)
                        assert bytes(response).endswith(b"hello")
                elif transport == "web":
                    async with web_request_execution(
                        tmp_path / "web",
                        {
                            "method": "GET",
                            "url": f"http://{destination.host}:{origin.port}/hello",
                        },
                        isolation_released=True,
                        upstream_proxy=proxy,
                    ) as peer:
                        snapshot = await peer.result()
                        assert isinstance(snapshot, dict)
                        assert snapshot["status_code"] == 200
                else:
                    async with bridge.client.open_http(
                        NetworkHttpRequestHead(
                            method="GET",
                            url=f"http://{destination.host}:{origin.port}/hello",
                        ),
                        _empty_body(),
                    ) as exchange:
                        assert exchange.head.status_code == 200
                        assert (
                            b"".join([block async for block in exchange.body])
                            == b"hello"
                        )
            finally:
                await bridge.server.close()
        assert seen
        assert all(entry["port"] == origin.port for entry in seen)
        if scheme == "socks5h":
            # The name is handed to the proxy, which resolves it.
            assert {entry["atyp"] for entry in seen} == {3}
            assert {entry["host"] for entry in seen} == {"proxy-only.invalid"}
        else:
            # The name is resolved here and the proxy is handed an address.
            assert {entry["atyp"] for entry in seen} == {1}
            assert {entry["host"] for entry in seen} == {"203.0.113.1"}


@pytest.mark.anyio
async def test_socks5_credentials_are_presented_and_never_recorded(
    tmp_path: Path,
) -> None:
    secret = "p@ss/word"  # pragma: allowlist secret
    with EchoOrigin() as echo:
        async with _socks5_proxy(echo.port, credentials=("agent", secret)) as (
            proxy_port,
            seen,
        ):
            destination = NetworkDestinationRequirement(
                host="203.0.113.7", port=echo.port
            )
            proxy = TaskEgressUpstreamProxy(
                endpoint=f"socks5h://agent:p%40ss%2Fword@127.0.0.1:{proxy_port}"  # pragma: allowlist secret
            )
            assert secret not in repr(proxy)
            assert "agent" not in proxy.diagnostic_endpoint
            assert secret not in proxy.diagnostic_endpoint
            bridge = await _bridge(
                tmp_path,
                _authority(
                    grants=_grants(destination.host, echo.port),
                    upstream_proxy=proxy,
                ),
            )
            try:
                async with bridge.client.open_tcp(destination) as stream:
                    await stream.send(b"hello")
                    assert await stream.receive() == b"hello"
            finally:
                await bridge.server.close()
        assert seen[0]["auth"] == ("agent", secret)

        wrong = TaskEgressUpstreamProxy(
            endpoint=f"socks5h://agent:wrong@127.0.0.1:{proxy_port}"  # pragma: allowlist secret
        )
        bridge = await _bridge(
            tmp_path / "wrong",
            _authority(
                grants=_grants("203.0.113.7", echo.port),
                upstream_proxy=wrong,
            ),
        )
        try:
            with pytest.raises(OSError) as refused:
                async with bridge.client.open_tcp(
                    NetworkDestinationRequirement(host="203.0.113.7", port=echo.port)
                ):
                    pass  # pragma: no cover
        finally:
            await bridge.server.close()
        assert "wrong" not in str(refused.value)


@pytest.mark.anyio
async def test_http_proxy_credentials_travel_as_basic_authorization(
    tmp_path: Path,
) -> None:
    with EchoOrigin() as echo:
        async with _connect_proxy(echo.port) as (proxy_port, requests):
            destination = NetworkDestinationRequirement(
                host="203.0.113.7", port=echo.port
            )
            bridge = await _bridge(
                tmp_path,
                _authority(
                    grants=_grants(destination.host, echo.port),
                    upstream_proxy=TaskEgressUpstreamProxy(
                        endpoint=f"http://agent:secret@127.0.0.1:{proxy_port}"  # pragma: allowlist secret
                    ),
                ),
            )
            try:
                async with bridge.client.open_tcp(destination) as stream:
                    await stream.send(b"hello")
                    assert await stream.receive() == b"hello"
            finally:
                await bridge.server.close()
        token = base64.b64encode(b"agent:secret").decode()  # pragma: allowlist secret
        assert f"Proxy-Authorization: Basic {token}".encode() in requests[0]


@pytest.mark.anyio
async def test_no_proxy_destinations_never_open_the_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host in ("direct.internal.invalid", b"direct.internal.invalid"):
            return original("203.0.113.1", port, *args, **kwargs)
        return original(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    async with _connect_proxy(1) as (proxy_port, requests):
        destination = NetworkDestinationRequirement(
            host="direct.internal.invalid", port=9
        )
        proxy = TaskEgressUpstreamProxy(
            endpoint=f"http://127.0.0.1:{proxy_port}", no_proxy=(".internal.invalid",)
        )
        bridge = await _bridge(
            tmp_path,
            _authority(
                grants=_grants(destination.host, 9),
                upstream_proxy=proxy,
                # Nothing answers the direct connection; how long it is tried
                # is not what this checks.
                policy=DEFAULT_NETWORK_STREAM_POLICY.model_copy(
                    update={"connect_timeout_seconds": 1.0}
                ),
            ),
        )
        try:
            # The direct connection to an unrouted address fails or times out;
            # what matters is that the proxy was never asked.
            with pytest.raises(OSError):
                async with bridge.client.open_tcp(destination):
                    pass  # pragma: no cover
        finally:
            await bridge.server.close()
    assert requests == []


@pytest.mark.parametrize(
    ("no_proxy", "host", "bypassed"),
    [
        (("example.com",), "example.com", True),
        (("example.com",), "api.example.com", True),
        ((".example.com",), "api.example.com", True),
        (("*.example.com",), "example.com", True),
        (("example.com",), "badexample.com", False),
        (("10.0.0.0/8",), "10.1.2.3", True),
        (("10.0.0.0/8",), "11.1.2.3", False),
        (("*",), "anything.test", True),
        (("example.com:8080",), "example.com", True),
        ((), "example.com", False),
    ],
)
def test_no_proxy_entries_name_hosts_the_way_http_clients_read_them(
    no_proxy: tuple[str, ...], host: str, bypassed: bool
) -> None:
    proxy = TaskEgressUpstreamProxy(endpoint="http://127.0.0.1:7890", no_proxy=no_proxy)

    assert proxy.bypasses(host) is bypassed


@pytest.mark.anyio
async def test_a_session_router_carries_an_external_destination_through_socks5() -> (
    None
):
    """The route a macOS Shell session's HTTP proxy and a Linux gateway both use."""

    with EchoOrigin() as echo:
        async with _socks5_proxy(echo.port) as (proxy_port, seen):
            destination = NetworkDestinationRequirement(
                host="203.0.113.9", port=echo.port
            )
            authority = _authority(
                grants=_grants(destination.host, echo.port),
                upstream_proxy=TaskEgressUpstreamProxy(
                    endpoint=f"socks5h://127.0.0.1:{proxy_port}"
                ),
            )
            router = TaskSessionEgressRouter(
                task_egress=authority, routes=TaskSessionNetworkRoutes()
            )
            async with router.open_tcp(destination) as stream:
                await stream.send(b"via-router")
                assert await stream.receive() == b"via-router"
        assert [entry["host"] for entry in seen] == ["203.0.113.9"]


@pytest.mark.anyio
async def test_a_socks_proxy_in_the_environment_does_not_crash_host_http_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "socks5h://127.0.0.1:9")

    async with httpx.AsyncClient(trust_env=True):
        pass
