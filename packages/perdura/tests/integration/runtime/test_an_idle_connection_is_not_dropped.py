"""A real Host answers a request on a connection its client still reuses."""

from __future__ import annotations

import selectors
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment

pytestmark = pytest.mark.contract_family("runtime.host")

# The Host as `perdura` serves it: its own uvicorn server on one bound
# listener, stopped by closing stdin.
_SERVE_HOST = """
import asyncio
import signal
import sys
from pathlib import Path
import anyio
from perdura.bootstrap.http_server import serve_bound_sockets, bind_listen_sockets
from perdura.infra.config.paths import build_instance_paths

listener, = bind_listen_sockets(('127.0.0.1',), port=0)
print(listener.getsockname()[1], flush=True)
paths = build_instance_paths(repo_root=Path.cwd(), instance_dir=Path(sys.argv[1]))

async def serve_with_test_clock():
    loop = asyncio.get_running_loop()
    wall = loop.time
    held = None
    offset = 0.0

    def now():
        return wall() + offset if held is None else held

    async def acknowledge():
        # Let timers due at the new instant run before the next request.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        print("clock ready", flush=True)

    def hold_or_advance():
        nonlocal held
        held = now() if held is None else held + float(sys.argv[2])
        asyncio.create_task(acknowledge())

    def resume():
        nonlocal held, offset
        if held is not None:
            offset = held - wall()
            held = None

    loop.time = now
    loop.add_signal_handler(signal.SIGUSR1, hold_or_advance)
    loop.add_signal_handler(signal.SIGUSR2, resume)
    try:
        await serve_bound_sockets([listener], paths, 10.0, True)
    finally:
        loop.remove_signal_handler(signal.SIGUSR1)
        loop.remove_signal_handler(signal.SIGUSR2)
        loop.time = wall

try:
    anyio.run(serve_with_test_clock)
finally:
    listener.close()
"""


def _health(port: int) -> bytes:
    return f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode()


def _response(connection: socket.socket) -> bytes:
    """Read one HTTP/1.1 response; empty when the Host closed the connection."""

    received = b""
    while b"\r\n\r\n" not in received:
        chunk = connection.recv(65536)
        if not chunk:
            return received
        received += chunk
    head, _, body = received.partition(b"\r\n\r\n")
    length = next(
        int(line.split(b":", 1)[1])
        for line in head.split(b"\r\n")
        if line.lower().startswith(b"content-length:")
    )
    while len(body) < length:
        chunk = connection.recv(65536)
        if not chunk:
            break
        body += chunk
    return head


def _wait_until_serving(port: int, host: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + RUNTIME_OBSERVATION_BUDGET_SECONDS
    while time.monotonic() < deadline:
        if host.poll() is not None:
            raise AssertionError(f"Host exited before serving: {host.returncode}")
        try:
            # product-budget: one health probe attempt; the loop retries until the Host answers or exits
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=5).is_success:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.2)
    raise AssertionError(
        f"Host did not serve /health within {RUNTIME_OBSERVATION_BUDGET_SECONDS}s"
    )


def _hold_or_advance_clock(host: subprocess.Popen[str]) -> None:
    assert host.stdout is not None
    host.send_signal(signal.SIGUSR1)
    with selectors.DefaultSelector() as ready:
        ready.register(host.stdout, selectors.EVENT_READ)
        assert ready.select(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS), (
            "Host did not acknowledge the test clock"
        )
        assert host.stdout.readline().strip() == "clock ready"


def test_a_connection_idle_past_the_client_keep_alive_bound_is_answered(
    tmp_path: Path,
) -> None:
    """The Host keeps an idle connection longer than a client reuses one.

    An httpx client, the SDK and CLI included, reuses an idle connection until
    its keep-alive bound. A Host that closes at that same bound can close a
    connection under the request the client just sent on it. Advance the
    serving loop past the client's bound while the connection is idle.
    """

    client_bound = httpx.Limits().keepalive_expiry
    assert client_bound is not None
    host = subprocess.Popen(  # noqa: S603 -- fixed interpreter argv, no shell
        [
            sys.executable,
            "-c",
            _SERVE_HOST,
            str(tmp_path / "instance"),
            str(client_bound + 0.5),
        ],
        env=host_subprocess_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert host.stdin is not None
    assert host.stdout is not None
    try:
        port = int(host.stdout.readline())
        _wait_until_serving(port, host)
        try:
            _hold_or_advance_clock(host)
            with socket.create_connection(
                ("127.0.0.1", port), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            ) as connection:
                connection.sendall(_health(port))
                assert _response(connection).startswith(b"HTTP/1.1 200")
                _hold_or_advance_clock(host)
                connection.sendall(_health(port))
                assert _response(connection).startswith(b"HTTP/1.1 200")
        finally:
            host.send_signal(signal.SIGUSR2)
    finally:
        host.stdin.close()
        try:
            host.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        except subprocess.TimeoutExpired:
            host.kill()
            host.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
