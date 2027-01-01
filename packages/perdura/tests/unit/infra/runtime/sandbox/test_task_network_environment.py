"""Task loopback is the Task network environment, not a stored permission.

Real socket probes retain the distinction between the Task network environment
and Host loopback. Network on reaches an owned endpoint with no stored rule.
Network off refuses before the socket is created, and no rule changes the route.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import cast

import pytest
from helpers.network_object_admission import endpoint_authority
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import create_tls_material
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkDatagramSocket,
    NetworkDestinationRequirement,
    NetworkHttpRequestHead,
    TaskEgressUpstreamProxy,
    network_body,
)
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.infra.runtime.sandbox.loopback_egress import TaskLoopbackStreamEgress
from perdura.infra.runtime.sandbox.network_egress import (
    TaskLoopbackEgress,
    TaskNetworkEnvironment,
    task_egress_environment,
    task_local_addresses,
)
from perdura.infra.runtime.sandbox.network_egress_transport import (
    UnixEgressClient,
    UnixEgressServer,
)
from perdura.infra.runtime.sandbox.temp_root import allocate_sandbox_socket_path

_BANNER = b"task-local-service"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class _LoopbackService:
    """One real listener on this machine's loopback, and who reached it."""

    def __init__(self, banner: bytes = _BANNER) -> None:
        self._banner = banner
        self.connections = 0
        self._connections_changed = threading.Condition()
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self.port = int(self._listener.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        while True:
            try:
                connection, _address = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            with self._connections_changed:
                self._connections_changed.notify_all()
            connection.recv(4096)
            connection.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Length: "
                + str(len(self._banner)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + self._banner
            )
            connection.close()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        # Closing alone does not wake a blocked accept() on Linux; shutting the
        # listener down does, and where it is refused the close already wakes it.
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        self._thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    def wait_for_connections(self, count: int) -> None:
        deadline = time.monotonic() + RUNTIME_OBSERVATION_BUDGET_SECONDS
        with self._connections_changed:
            while self.connections < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._connections_changed.wait(timeout=remaining)


@contextmanager
def _service(banner: bytes = _BANNER) -> Iterator[_LoopbackService]:
    running = _LoopbackService(banner)
    running.start()
    try:
        yield running
    finally:
        running.stop()


def _empty_body() -> AsyncIterator[bytes]:
    return network_body(b"", block_bytes=1024)


def _task_local(port: int, *, host: str = "localhost") -> NetworkDestinationRequirement:
    return NetworkDestinationRequirement(
        host=host,
        port=port,
    )


@pytest.mark.anyio
async def test_a_task_local_endpoint_needs_no_permission_and_files_none() -> None:
    """The whole of the Task's own environment, with an empty permission set.

    A Task holding no explicit endpoint grant reaches its own service, and
    nothing about it is offered as a permission the Agent could request — there
    is no decision for one to carry.
    """

    with _service() as service:
        authority = endpoint_authority()

        async with authority.open_tcp(_task_local(service.port)) as stream:
            await stream.send(b"GET /x HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert _BANNER in await stream.receive()

        async with authority.open_http(
            NetworkHttpRequestHead(
                method="GET", url=f"http://localhost:{service.port}/x"
            ),
            _empty_body(),
        ) as exchange:
            body = b"".join([block async for block in exchange.body])

    assert exchange.head.status_code == 200
    assert body == _BANNER
    assert service.connections == 2


@pytest.mark.anyio
async def test_network_off_refuses_even_a_task_owned_endpoint() -> None:
    """Owned Task loopback still refuses before contact when network is off."""

    with _service() as service:
        authority = endpoint_authority(
            network=False,
            approval=ApprovalPolicy.NEVER,
        )
        with pytest.raises(NetworkEgressDenied) as refused:
            async with authority.open_tcp(_task_local(service.port)):
                raise AssertionError(
                    "Network off must refuse before the socket is created"
                )
        assert refused.value.refusal is not None
        assert refused.value.refusal.kind.value == "denied"

    assert service.connections == 0


@pytest.mark.anyio
async def test_every_loopback_spelling_reaches_the_same_service() -> None:
    """One endpoint, one identity, whichever spelling a Task wrote.

    Only the spellings this machine actually assigns to its loopback interface
    are dialled here. Which addresses of the loopback block an operating system
    binds is that system's business; that every one of them is read as the
    Task's own environment is this repository's, and the identity test states
    that separately.
    """

    with _service() as service:
        authority = endpoint_authority()
        for host in ("localhost", "127.0.0.1", "ip6-localhost"):
            async with authority.open_tcp(_task_local(service.port, host=host)):
                pass

        service.wait_for_connections(3)
    assert service.connections == 3


async def test_with_no_session_a_loopback_destination_reaches_the_host() -> None:
    """No namespace is published, so nothing of the Task's own can be listening.

    The Host's loopback is where the destination goes, after the same admission
    as any Task endpoint: nothing is requestable and nothing is refused.
    """

    with _service() as service:
        authority = endpoint_authority()

        async with authority.open_tcp(_task_local(service.port)) as stream:
            await stream.send(b"GET /x HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert _BANNER in await stream.receive()

    assert service.connections == 1


class _PublishedRoute(TaskLoopbackEgress):
    """A published route standing for a namespace, with a fixed listening answer."""

    def __init__(self, *, listening: bool) -> None:
        super().__init__(environment=task_egress_environment({}))
        self._listening = listening
        self.asked: list[str] = []

    async def has_listener(self, destination: NetworkDestinationRequirement) -> bool:
        self.asked.append(destination.matcher_candidate)
        return self._listening


@pytest.mark.anyio
async def test_a_task_listener_is_preferred_to_the_host_loopback() -> None:
    """The published namespace answers when it reports a listener on the port."""

    with _service(b"task") as in_task, _service(b"host") as on_host:
        environment = TaskNetworkEnvironment()
        route = _PublishedRoute(listening=True)
        environment.publish(route)

        async with environment.route().open_tcp(_task_local(in_task.port)) as stream:
            await stream.send(b"GET /x HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert b"task" in await stream.receive()

        assert route.asked == [f"localhost|{in_task.port}"]
        assert on_host.connections == 0
    assert in_task.connections == 1


@pytest.mark.anyio
async def test_without_a_task_listener_the_host_loopback_answers() -> None:
    """A published namespace that reports no listener hands the call to the Host."""

    with _service(b"task") as in_task, _service(b"host") as on_host:
        environment = TaskNetworkEnvironment()
        environment.publish(_PublishedRoute(listening=False))

        async with environment.route().open_http(
            NetworkHttpRequestHead(
                method="GET", url=f"http://localhost:{on_host.port}/x"
            ),
            _empty_body(),
        ) as exchange:
            body = b"".join([block async for block in exchange.body])

    assert body == b"host"
    assert on_host.connections == 1
    assert in_task.connections == 0


@pytest.mark.anyio
async def test_a_withdrawn_route_leaves_the_host_loopback() -> None:
    with _service() as service:
        environment = TaskNetworkEnvironment()
        route = _PublishedRoute(listening=True)
        environment.publish(route)
        environment.withdraw(route)

        async with environment.route().open_tcp(_task_local(service.port)) as stream:
            await stream.send(b"GET /x HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert _BANNER in await stream.receive()
        assert route.asked == []


@pytest.mark.anyio
async def test_a_loopback_datagram_stays_in_the_task_namespace() -> None:
    """There is no listener to read for a datagram, so it is never forwarded."""

    class _Datagrams(_PublishedRoute):
        reached = False

        @asynccontextmanager
        async def open_udp(
            self, destination: NetworkDestinationRequirement
        ) -> AsyncIterator[NetworkDatagramSocket]:
            self.reached = True
            yield cast(NetworkDatagramSocket, object())

    environment = TaskNetworkEnvironment()
    route = _Datagrams(listening=False)
    environment.publish(route)

    async with environment.route().open_udp(_task_local(5353)):
        pass

    assert route.reached
    assert route.asked == []


@pytest.mark.anyio
async def test_the_host_loopback_owner_admits_then_dials_the_host() -> None:
    """The endpoint behind a gateway's forward: admitted first, never proxied."""

    with _service() as service:
        authority = endpoint_authority()
        owner = authority.for_host_loopback()

        async with owner.open_tcp(_task_local(service.port)) as stream:
            await stream.send(b"GET /x HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert _BANNER in await stream.receive()

    assert service.connections == 1


@pytest.mark.anyio
async def test_the_host_loopback_owner_follows_the_network_setting() -> None:
    with _service() as service:
        owner = endpoint_authority(
            network=False, approval=ApprovalPolicy.NEVER
        ).for_host_loopback()

        with pytest.raises(NetworkEgressDenied):
            async with owner.open_tcp(_task_local(service.port)):
                raise AssertionError("a refused forward must not connect")

    assert service.connections == 0


@pytest.mark.anyio
async def test_the_host_loopback_owner_carries_only_loopback_and_no_datagrams() -> None:
    owner = endpoint_authority().for_host_loopback()

    with pytest.raises(NetworkEgressDenied):
        async with owner.open_tcp(
            NetworkDestinationRequirement(host="api.example.test", port=443)
        ):
            pass
    with pytest.raises(NetworkEgressDenied):
        async with owner.open_udp(_task_local(5353)):
            pass


@pytest.mark.anyio
async def test_the_upstream_proxy_is_never_used_for_loopback() -> None:
    """A configured proxy that would refuse every connection is not asked."""

    with _service() as service:
        authority = endpoint_authority(
            upstream_proxy=TaskEgressUpstreamProxy(endpoint="http://127.0.0.1:9"),
        )
        for owner in (authority, authority.for_host_loopback()):
            async with owner.open_tcp(_task_local(service.port)) as stream:
                await stream.send(b"GET /x HTTP/1.1\r\nHost: localhost\r\n\r\n")
                assert _BANNER in await stream.receive()

    assert service.connections == 2


@pytest.mark.anyio
async def test_a_source_address_is_the_one_a_task_server_sees() -> None:
    """The gateway dials the namespace from its reserved address."""

    seen: list[str] = []

    def _serve(listener: socket.socket) -> None:
        connection, address = listener.accept()
        seen.append(address[0])
        connection.close()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        thread = threading.Thread(target=_serve, args=(listener,), daemon=True)
        thread.start()
        owner = TaskLoopbackEgress(
            environment=task_egress_environment({}), source_address="127.0.0.1"
        )
        async with owner.open_tcp(
            _task_local(int(listener.getsockname()[1]), host="127.0.0.1")
        ):
            pass
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    assert seen == ["127.0.0.1"]


@pytest.mark.anyio
async def test_the_task_local_owner_carries_nothing_but_the_task() -> None:
    """It holds no route out, so an external destination is not its to refuse."""

    owner = TaskLoopbackEgress(environment=task_egress_environment({}))
    external = NetworkDestinationRequirement(
        host="api.example.test",
        port=443,
    )

    with pytest.raises(NetworkEgressDenied, match="task-local destination"):
        async with owner.open_tcp(external):
            pass


def test_a_task_local_name_is_carried_to_both_loopback_families() -> None:
    """A literal is dialled as written; a name is one identity on both families.

    A Task binds one family and addresses the endpoint by name, so an owner
    that kept only one would lose a service the Task itself started.
    """

    assert task_local_addresses(_task_local(5173)) == ("127.0.0.1", "::1")
    assert task_local_addresses(_task_local(5173, host="::1")) == ("::1",)
    assert task_local_addresses(_task_local(5173, host="127.1.2.3")) == ("127.1.2.3",)


@pytest.mark.anyio
async def test_host_http_and_https_cross_a_raw_tcp_published_task_route(
    tmp_path: Path,
) -> None:
    """Host-side HTTP and TLS run over the gateway's raw TCP-only loopback bridge."""

    material = create_tls_material(tmp_path / "tls", "localhost")
    tls_context = material.server_context()

    async def _serve_tls(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\nConnection: close\r\n\r\n"
                b"tls-banner"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    tls_server = await asyncio.start_server(_serve_tls, "127.0.0.1", 0, ssl=tls_context)
    assert tls_server.sockets is not None
    tls_port = int(tls_server.sockets[0].getsockname()[1])

    socket_path = allocate_sandbox_socket_path("perdura-tl")
    with _service(b"http-banner") as http_service:
        listening_ports = {http_service.port, tls_port}

        async def _listening(destination: NetworkDestinationRequirement) -> bool:
            return destination.port in listening_ports

        bridge_server = UnixEgressServer(
            path=socket_path,
            authority=TaskLoopbackStreamEgress(policy=DEFAULT_NETWORK_STREAM_POLICY),
            listening=_listening,
        )
        await bridge_server.start()
        try:
            environment = TaskNetworkEnvironment(
                task_environment={"SSL_CERT_FILE": str(material.ca_cert_path)},
            )
            environment.publish(
                UnixEgressClient(
                    socket_path=socket_path,
                    policy=DEFAULT_NETWORK_STREAM_POLICY,
                )
            )
            async with environment.route().open_http(
                NetworkHttpRequestHead(
                    method="GET",
                    url=f"http://localhost:{http_service.port}/banner",
                ),
                _empty_body(),
            ) as http_exchange:
                http_body = b"".join([block async for block in http_exchange.body])

            async with environment.route().open_http(
                NetworkHttpRequestHead(
                    method="GET",
                    url=f"https://localhost:{tls_port}/secure",
                ),
                _empty_body(),
            ) as https_exchange:
                https_body = b"".join([block async for block in https_exchange.body])
        finally:
            await bridge_server.close()
            tls_server.close()
            await tls_server.wait_closed()

    assert http_exchange.head.status_code == 200
    assert http_body == b"http-banner"
    assert https_exchange.head.status_code == 200
    assert https_body == b"tls-banner"
