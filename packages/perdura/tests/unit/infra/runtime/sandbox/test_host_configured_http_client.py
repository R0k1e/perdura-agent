"""What a Host-side client stack can and cannot reach through its egress owner.

Behavior only: a real loopback origin, a real client stack, and the two answers
an operator-configured owner gives — the endpoint it was configured with is
carried, and every other endpoint is refused before any connection.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import anyio
import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkHttpExchange,
    NetworkHttpRequestHead,
    NetworkHttpResponseHead,
    NetworkHttpTimeoutCaps,
    TaskEgressUpstreamProxy,
    network_body,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied, http_destination
from perdura.infra.runtime.sandbox.network_egress import (
    HostConfiguredEgress,
    host_configured_egress,
    host_process_egress_environment,
    stream_http,
)
from perdura.infra.runtime.sandbox.network_egress_transport import (
    UnixEgressClient,
    UnixEgressServer,
)
from perdura.infra.runtime.sandbox.temp_root import allocate_sandbox_socket_path
from perdura.plugins.network_httpx import (
    EgressAsyncTransport,
    host_configured_blocking_client,
    host_configured_client,
)

# A limit the exchange must never reach: only the smaller limit can end it
# within the observation backstop.
_UNREACHED_LIMIT_SECONDS = RUNTIME_OBSERVATION_BUDGET_SECONDS * 2


class _EchoHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = json.dumps({"path": self.path}).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        payload = self.rfile.read(length)
        self.send_response(201)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@pytest.fixture
def origin() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _EchoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


def test_a_configured_endpoint_keeps_the_literal_it_was_written_as(
    origin: str,
) -> None:
    egress = host_configured_egress(http_destination(origin))

    assert egress.endpoint.host == "127.0.0.1"


async def test_the_configured_endpoint_is_carried_in_both_directions(
    origin: str,
) -> None:
    async with host_configured_client(host_configured_egress, origin) as client:
        fetched = await client.get(f"{origin}/hello")
        posted = await client.post(f"{origin}/echo", json={"k": 1})

    assert fetched.status_code == 200
    assert fetched.json() == {"path": "/hello"}
    assert posted.status_code == 201
    assert posted.json() == {"k": 1}


async def test_any_other_endpoint_is_refused_before_a_connection(
    origin: str,
) -> None:
    async with host_configured_client(host_configured_egress, origin) as client:
        with pytest.raises(NetworkEgressDenied) as denial:
            await client.get("http://127.0.0.1:1/elsewhere")

    assert denial.value.refusal is None


def test_a_synchronous_caller_reaches_the_same_one_endpoint(origin: str) -> None:
    with host_configured_blocking_client(host_configured_egress, origin) as client:
        fetched = client.get(f"{origin}/sync")
        posted = client.post(f"{origin}/sync", json={"z": 2})

        with pytest.raises(NetworkEgressDenied):
            client.get("http://127.0.0.1:1/elsewhere")

    assert fetched.json() == {"path": "/sync"}
    assert posted.json() == {"z": 2}


async def test_custom_async_transport_honors_httpx_read_timeout() -> None:
    class SlowEgress:
        policy = DEFAULT_NETWORK_STREAM_POLICY

        @asynccontextmanager
        async def open_http(
            self,
            head: NetworkHttpRequestHead,
            body: AsyncIterator[bytes],
        ) -> AsyncIterator[NetworkHttpExchange]:
            del head
            async for _ in body:
                pass

            async def response_body() -> AsyncIterator[bytes]:
                await anyio.sleep(0.05)
                yield b"late"

            yield NetworkHttpExchange(
                head=NetworkHttpResponseHead(
                    status_code=200,
                    headers=(),
                    url="http://example.test/",
                ),
                body=response_body(),
            )

    async with httpx.AsyncClient(
        transport=EgressAsyncTransport(SlowEgress()),
        timeout=httpx.Timeout(0.01),
    ) as client:
        with pytest.raises(TimeoutError):
            await client.get("http://example.test/")


@pytest.fixture
async def held_headers_origin():
    """Accept a complete request, then hold headers until the reader releases it."""
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            if request.startswith(b"CONNECT "):
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await reader.readuntil(b"\r\n\r\n")
            entered.set()
            await release.wait()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
            )
            await writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finished.set()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    address = server.sockets[0].getsockname()
    try:
        yield f"http://127.0.0.1:{address[1]}", entered, release
    finally:
        release.set()
        server.close()
        await server.wait_closed()
        if entered.is_set():
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await finished.wait()


async def test_connected_http_request_waits_for_headers_under_read_limit(
    held_headers_origin,
) -> None:
    origin, entered, release = held_headers_origin
    policy = DEFAULT_NETWORK_STREAM_POLICY.model_copy(
        update={"connect_timeout_seconds": 0.2, "idle_timeout_seconds": 3.0}
    )
    owner = HostConfiguredEgress(endpoint=http_destination(origin), policy=policy)
    async with httpx.AsyncClient(
        transport=EgressAsyncTransport(owner),
        timeout=httpx.Timeout(connect=0.2, read=3, write=3, pool=0.2),
    ) as client:
        pending = asyncio.create_task(client.get(origin))
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await entered.wait()
            # This explicit deadline runs only after the origin accepted the
            # request. No response is released during the connect-limit window.
            with anyio.move_on_after(0.6):
                await release.wait()
            release.set()
            response = await pending
            assert response.status_code == 200
            assert response.text == "ok"
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize(
    "owner_read,caller_read",
    [(_UNREACHED_LIMIT_SECONDS, 0.05), (0.05, _UNREACHED_LIMIT_SECONDS)],
)
async def test_header_read_keeps_both_owner_and_caller_limits(
    held_headers_origin, owner_read: float, caller_read: float
) -> None:
    origin, entered, release = held_headers_origin
    policy = DEFAULT_NETWORK_STREAM_POLICY.model_copy(
        update={"connect_timeout_seconds": 1.0, "idle_timeout_seconds": owner_read}
    )
    owner = HostConfiguredEgress(endpoint=http_destination(origin), policy=policy)
    async with httpx.AsyncClient(
        transport=EgressAsyncTransport(owner),
        timeout=httpx.Timeout(connect=1, read=caller_read, write=2, pool=1),
    ) as client:
        pending = asyncio.create_task(client.get(origin))
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await entered.wait()
                with pytest.raises(httpx.ReadTimeout):
                    await pending
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


async def test_cancelling_a_header_wait_closes_the_client_exchange(
    held_headers_origin,
) -> None:
    origin, entered, release = held_headers_origin
    async with host_configured_client(host_configured_egress, origin) as client:
        pending = asyncio.create_task(client.get(origin))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await entered.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        release.set()


async def test_a_caller_header_read_cap_crosses_the_unix_bridge(
    held_headers_origin,
) -> None:
    origin, entered, release = held_headers_origin
    policy = DEFAULT_NETWORK_STREAM_POLICY.model_copy(
        update={"idle_timeout_seconds": _UNREACHED_LIMIT_SECONDS}
    )
    owner = HostConfiguredEgress(endpoint=http_destination(origin), policy=policy)
    socket_path = allocate_sandbox_socket_path("header-cap")
    bridge = UnixEgressServer(path=socket_path, authority=owner)
    await bridge.start()
    remote = UnixEgressClient(socket_path=socket_path, policy=owner.policy)
    try:
        async with httpx.AsyncClient(
            transport=EgressAsyncTransport(remote),
            timeout=httpx.Timeout(connect=1, read=0.05, write=2, pool=1),
        ) as client:
            pending = asyncio.create_task(client.get(origin))
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
                    with pytest.raises(OSError, match="ReadTimeout"):
                        await pending
            finally:
                release.set()
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
    finally:
        await bridge.close()


@pytest.mark.parametrize("caller_read", [0.05, 3.0])
async def test_proxy_header_wait_uses_the_capped_read_phase(
    held_headers_origin, caller_read: float
) -> None:
    origin, entered, release = held_headers_origin
    policy = DEFAULT_NETWORK_STREAM_POLICY.model_copy(
        update={"connect_timeout_seconds": 0.2, "idle_timeout_seconds": 3.0}
    )
    head = NetworkHttpRequestHead(
        method="GET",
        url="http://example.test/",
        timeouts=NetworkHttpTimeoutCaps(connect=0.2, read=caller_read),
    )

    async def fetch() -> int:
        async with stream_http(
            head,
            network_body(b"", block_bytes=policy.block_bytes),
            policy=policy,
            environment=host_process_egress_environment(),
            addresses=("203.0.113.1",),
            proxy=TaskEgressUpstreamProxy(endpoint=origin),
        ) as exchange:
            return exchange.head.status_code

    pending = asyncio.create_task(fetch())
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await entered.wait()
        if caller_read < policy.connect_timeout_seconds:
            with pytest.raises(httpx.ReadTimeout):
                await pending
        else:
            with anyio.move_on_after(0.6):
                await release.wait()
            release.set()
            assert await pending == 200
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("ending", ["timeout", "cancel"])
async def test_proxy_tunnel_acquisition_releases_its_socket(ending: str) -> None:
    entered = asyncio.Event()
    disconnected = asyncio.Event()
    received: list[bytes] = []

    async def hold_tunnel(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            entered.set()
            received.append(await reader.read(1))
        except asyncio.IncompleteReadError:
            # A short connect limit can end the acquisition before its
            # CONNECT head arrives: the socket is still released.
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            disconnected.set()

    server = await asyncio.start_server(hold_tunnel, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    head = NetworkHttpRequestHead(
        method="GET",
        url="http://example.test/",
        # Only the timeout ending reaches its connect limit; a cancelled
        # acquisition must still be waiting when it is cancelled.
        timeouts=NetworkHttpTimeoutCaps(
            connect=0.2 if ending == "timeout" else _UNREACHED_LIMIT_SECONDS
        ),
    )

    async def fetch() -> None:
        async with stream_http(
            head,
            network_body(b"", block_bytes=DEFAULT_NETWORK_STREAM_POLICY.block_bytes),
            policy=DEFAULT_NETWORK_STREAM_POLICY.model_copy(
                update={"connect_timeout_seconds": _UNREACHED_LIMIT_SECONDS}
            ),
            environment=host_process_egress_environment(),
            addresses=("203.0.113.1",),
            proxy=TaskEgressUpstreamProxy(endpoint=f"http://127.0.0.1:{port}"),
        ):
            raise AssertionError("The held proxy did not complete its CONNECT response")

    pending = asyncio.create_task(fetch())
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            if ending == "cancel":
                await entered.wait()
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                with pytest.raises(TimeoutError):
                    await pending
            await disconnected.wait()
            # The proxy read end-of-stream, never a byte after the head.
            assert received == ([b""] if entered.is_set() else [])
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        server.close()
        await server.wait_closed()
