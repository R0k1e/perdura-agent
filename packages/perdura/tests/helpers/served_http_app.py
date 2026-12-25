"""Serve one real FastAPI test application on an ephemeral loopback port."""

from __future__ import annotations

import socket
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager

import anyio
import httpx
import uvicorn
from fastapi import FastAPI
from perdura.bootstrap.http_server import HTTP_KEEP_ALIVE_SECONDS

from helpers.http_app import bind_test_http_authority
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

# An outer deadline must exceed every inner one it contains. httpx defaults to
# 5s, which is exactly TAILSCALE_COMMAND_TIMEOUT_SECONDS, so a client left on
# the default gives up at the same instant the endpoint's own inner bound does
# and routing cost alone decides the race. GET /ui-api/v1/backend/section takes
# two such observations unconditionally, so its inner bound is 10s before any
# other work. The shared observation backstop leaves room for that and states a
# deadline instead of inheriting a library's guess about a request it knows
# nothing about.
SERVED_APP_CLIENT_TIMEOUT_SECONDS = RUNTIME_OBSERVATION_BUDGET_SECONDS


def served_app_client(base_url: str, *, token: str | None = None) -> httpx.AsyncClient:
    """A client whose deadline exceeds the inner bounds of what it calls."""
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=SERVED_APP_CLIENT_TIMEOUT_SECONDS,
        headers={"Authorization": f"Bearer {token}"} if token is not None else {},
    )


class SignalFreeUvicornServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class _ObservedUvicornServer(SignalFreeUvicornServer):
    def __init__(
        self,
        config: uvicorn.Config,
        *,
        ready: anyio.Event,
        stopped: anyio.Event,
    ) -> None:
        super().__init__(config)
        self._ready = ready
        self._stopped = stopped

    async def startup(
        self,
        sockets: list[socket.socket] | None = None,
    ) -> None:
        await super().startup(sockets=sockets)
        self._ready.set()

    async def shutdown(
        self,
        sockets: list[socket.socket] | None = None,
    ) -> None:
        await super().shutdown(sockets=sockets)
        self._stopped.set()


def open_loopback_listener() -> socket.socket:
    listen_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listen_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listen_socket.bind(("127.0.0.1", 0))
    listen_socket.listen(128)
    listen_socket.set_inheritable(True)
    return listen_socket


@asynccontextmanager
async def serve_http_app(
    app: FastAPI,
    *,
    before_lifespan: Callable[[int], None] | None = None,
    listener: socket.socket | None = None,
) -> AsyncGenerator[str]:
    """Serve ``app`` on loopback while the caller owns its lifespan."""

    listen_socket = listener if listener is not None else open_loopback_listener()
    bound = listen_socket.getsockname()
    port = int(bound[1])
    base_url = f"http://127.0.0.1:{port}"
    bind_test_http_authority(app, local_url=base_url)
    if before_lifespan is not None:
        before_lifespan(port)
    ready = anyio.Event()
    stopped = anyio.Event()
    server = _ObservedUvicornServer(
        uvicorn.Config(
            app,
            access_log=False,
            factory=False,
            lifespan="off",
            log_config=None,
            timeout_keep_alive=HTTP_KEEP_ALIVE_SECONDS,
        ),
        ready=ready,
        stopped=stopped,
    )
    try:
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(server.serve, [listen_socket])
            await ready.wait()
            try:
                yield base_url
            finally:
                server.should_exit = True
                await stopped.wait()
                task_group.cancel_scope.cancel()
    finally:
        listen_socket.close()


__all__ = ["open_loopback_listener", "serve_http_app"]
