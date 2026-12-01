from __future__ import annotations

import asyncio
import json
import socket
import struct
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import perdura
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.sdk import (
    Client,
    ClientCallOptions,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    RemoteProblem,
    RemoteProblemKind,
    RequestId,
    TransportFailureKind,
)
from perdura.sdk.errors import (
    ClientClosedTransportFailure,
    ProtocolTransportFailure,
    UnavailableTransportFailure,
)
from returns.result import Failure, Success


def _run_spec() -> ContextCreateSpec:
    return ContextCreateSpec(model_id="test-model", mcp_servers=())


def _result() -> ContextCreated:
    return ContextCreated(
        context_id="context-1", channel_id="channel-1", message_cursor="cursor-1"
    )


class _TrackingTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, content=_result().model_dump_json())

    async def aclose(self) -> None:
        self.closed = True


class _BlockingTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        del request
        self.started.set()
        await asyncio.Event().wait()
        raise RuntimeError("[_BlockingTransport] unreachable response path")

    async def aclose(self) -> None:
        self.closed = True


class _ExternalConsumerHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = json.dumps(
            {
                "context_id": "context-1",
                "status": "returned",
                "output": {"answer": 4},
                "usage": {},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        body = _result().model_dump_json().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _KeepAliveCountServer(ThreadingHTTPServer):
    accepted_connections: int = 0


class _RstOnReusedKeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _KeepAliveCountServer

    def setup(self) -> None:
        super().setup()
        self.server.accepted_connections += 1
        self._answered = False

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        if self._answered:
            linger = struct.pack("ii", 1, 0)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            self.close_connection = True
            return
        self._answered = True
        body = _result().model_dump_json().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = False


class _KeepOpenKeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _KeepAliveCountServer

    def setup(self) -> None:
        super().setup()
        self.server.accepted_connections += 1

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        body = _result().model_dump_json().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = False


@pytest.mark.asyncio
async def test_connected_context_uses_canonical_route_and_propagates_call_options() -> (
    None
):
    transport = _TrackingTransport()
    context = ClientCallOptions(request_id=RequestId("request-1"))
    async with Client.connect(
        "http://run.example",
        transport=transport,
    ) as client:
        result = await client.with_call_options(context).contexts.create(
            ContextCreateRequest(goal="compute", spec=_run_spec()),
            idempotency_key=IdempotencyKey("run-compute"),
        )

    assert result == Success(_result())
    assert transport.requests[0].url.path == "/api/v1/contexts"
    assert transport.requests[0].method == "POST"
    assert transport.requests[0].headers["X-Request-ID"] == "request-1"
    assert transport.closed
    closed_result = await client.contexts.create(
        ContextCreateRequest(goal="after-close", spec=_run_spec()),
        idempotency_key=IdempotencyKey("run-after-close"),
    )
    assert isinstance(closed_result, Failure)
    closed_failure = closed_result.failure()
    assert isinstance(closed_failure, ClientClosedTransportFailure)
    assert closed_failure.kind is TransportFailureKind.CLIENT_CLOSED
    assert len(transport.requests) == 1


@pytest.mark.asyncio
async def test_connected_client_supports_concurrent_calls_on_one_transport() -> None:
    request_ids: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        request_ids.append(request.headers["X-Request-ID"])
        await asyncio.sleep(0)
        return httpx.Response(200, content=_result().model_dump_json())

    async with Client.connect(
        "http://run.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        results = await asyncio.gather(
            client.contexts.create(
                ContextCreateRequest(goal="first", spec=_run_spec()),
                idempotency_key=IdempotencyKey("run-first"),
            ),
            client.contexts.create(
                ContextCreateRequest(goal="second", spec=_run_spec()),
                idempotency_key=IdempotencyKey("run-second"),
            ),
        )

    assert results == [Success(_result()), Success(_result())]
    assert len(set(request_ids)) == 2


@pytest.mark.asyncio
async def test_connected_client_closes_transport_after_call_cancellation() -> None:
    transport = _BlockingTransport()
    async with Client.connect(
        "http://run.example",
        transport=transport,
    ) as client:
        pending_call = asyncio.create_task(
            client.contexts.create(
                ContextCreateRequest(goal="compute", spec=_run_spec()),
                idempotency_key=IdempotencyKey("run-cancelled"),
            )
        )
        await transport.started.wait()
        pending_call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending_call

    assert transport.closed


@pytest.mark.asyncio
async def test_connected_client_normalizes_transport_and_protocol_failures() -> None:
    async def unavailable(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with Client.connect(
        "http://run.example",
        transport=httpx.MockTransport(unavailable),
    ) as client:
        unavailable_result = await client.contexts.create(
            ContextCreateRequest(goal="compute", spec=_run_spec()),
            idempotency_key=IdempotencyKey("run-unavailable"),
        )

    async def malformed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{}")

    async with Client.connect(
        "http://run.example",
        transport=httpx.MockTransport(malformed),
    ) as client:
        malformed_result = await client.contexts.create(
            ContextCreateRequest(goal="compute", spec=_run_spec()),
            idempotency_key=IdempotencyKey("run-malformed"),
        )

    assert isinstance(unavailable_result, Failure)
    unavailable_failure = unavailable_result.failure()
    assert isinstance(unavailable_failure, UnavailableTransportFailure)
    assert unavailable_failure.kind is TransportFailureKind.UNAVAILABLE
    assert isinstance(malformed_result, Failure)
    malformed_failure = malformed_result.failure()
    assert isinstance(malformed_failure, ProtocolTransportFailure)
    assert malformed_failure.kind is TransportFailureKind.PROTOCOL


@pytest.mark.asyncio
async def test_connected_client_replaces_a_closed_idle_keep_alive() -> None:
    server = _KeepAliveCountServer(("127.0.0.1", 0), _RstOnReusedKeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    request = ContextCreateRequest(goal="idle-keep-alive", spec=_run_spec())
    try:
        async with Client.connect(f"http://127.0.0.1:{server.server_port}") as client:
            first = await client.contexts.create(
                request, idempotency_key=IdempotencyKey("idle-keep-alive-1")
            )
            second = await client.contexts.create(
                request, idempotency_key=IdempotencyKey("idle-keep-alive-2")
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert first == Success(_result())
    assert second == Success(_result())
    assert server.accepted_connections == 2


@pytest.mark.asyncio
async def test_connected_client_reuses_an_open_keep_alive() -> None:
    server = _KeepAliveCountServer(("127.0.0.1", 0), _KeepOpenKeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    request = ContextCreateRequest(goal="open-keep-alive", spec=_run_spec())
    try:
        async with Client.connect(f"http://127.0.0.1:{server.server_port}") as client:
            first = await client.contexts.create(
                request, idempotency_key=IdempotencyKey("open-keep-alive-1")
            )
            second = await client.contexts.create(
                request, idempotency_key=IdempotencyKey("open-keep-alive-2")
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert first == Success(_result())
    assert second == Success(_result())
    assert server.accepted_connections == 1


@pytest.mark.asyncio
async def test_connected_client_preserves_validated_remote_problem() -> None:
    async def forbidden(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "detail": {
                    "code": "forbidden",
                    "message": "The principal cannot execute this run.",
                    "detail": {"capability": "runs:execute"},
                    "request_id": "request-remote",
                }
            },
        )

    async with Client.connect(
        "http://run.example",
        transport=httpx.MockTransport(forbidden),
    ) as client:
        result = await client.contexts.create(
            ContextCreateRequest(goal="compute", spec=_run_spec()),
            idempotency_key=IdempotencyKey("run-forbidden"),
        )

    assert isinstance(result, Failure)
    failure = result.failure()
    assert isinstance(failure, RemoteProblem)
    assert failure.code is RemoteProblemKind.FORBIDDEN
    assert failure.request_id == "request-remote"


def test_external_benchmark_scorer_uses_only_public_sdk(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ExternalConsumerHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    consumer = """
import asyncio
import json
import sys

from returns.result import Success
from perdura.sdk import Client, IdempotencyKey, ContextId, ContextCreateRequest, ContextCreateSpec


async def main() -> None:
    async with Client.connect(sys.argv[1]) as client:
        result = await client.contexts.create(
            ContextCreateRequest(
                goal="score this benchmark item",
                spec=ContextCreateSpec(model_id="test-model", mcp_servers=()),
            ),
            idempotency_key=IdempotencyKey("benchmark-run"),
        )
    if not isinstance(result, Success):
        raise SystemExit(str(result.failure()))
    async with Client.connect(sys.argv[1]) as client:
        goal = (await client.contexts.result(ContextId(result.unwrap().context_id), wait_for_result=True)).unwrap()
    print(json.dumps({"score": goal.output["answer"], "outcome": goal.status.value}))


asyncio.run(main())
"""
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                consumer,
                f"http://127.0.0.1:{server.server_port}",
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=tmp_path,
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            env=subprocess_environment(),
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == {"score": 4, "outcome": "returned"}


def test_package_root_has_no_run_api() -> None:
    forbidden = {
        "Http" + "RunClient",
        "Local" + "RunClient",
        "Run" + "Client",
        "RunRequest",
        "RunResult",
        "RunSpec",
    }

    assert forbidden.isdisjoint(dir(perdura))


def test_client_requires_a_lifecycle_factory() -> None:
    with pytest.raises(TypeError, match=r"Client\.connect"):
        Client()
