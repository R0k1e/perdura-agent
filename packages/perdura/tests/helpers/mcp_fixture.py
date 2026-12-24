"""A local MCP server whose lifetime owns no process-wide signal handlers."""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import anyio
import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import SignalFreeUvicornServer


class _AuthRecordingApp:
    def __init__(self, app: ASGIApp, headers: list[str | None]) -> None:
        self._app = app
        self._headers = headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            self._headers.append(
                Request(scope, receive=receive).headers.get("authorization")
            )
        await self._app(scope, receive, send)


class _UnauthorizedApp:
    """Answer every request 401, as a server that needs a credential does."""

    def __init__(self, requests: list[str | None]) -> None:
        self._requests = requests

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            raise RuntimeError(f"unexpected ASGI scope type={scope['type']!r}")
        self._requests.append(
            Request(scope, receive=receive).headers.get("authorization")
        )
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [(b"content-length", b"0")],
            }
        )
        await send({"type": "http.response.body", "body": b""})


class _McpServer(SignalFreeUvicornServer):
    def __init__(self, config: uvicorn.Config, ready: anyio.Event) -> None:
        super().__init__(config)
        self._ready = ready

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if not self.started:
            raise RuntimeError("The MCP fixture did not acknowledge server startup")
        self._ready.set()


@asynccontextmanager
async def running_mcp_fixture(
    mcp: FastMCP,
    headers: list[str | None] | None = None,
    *,
    wrap: Callable[[ASGIApp], ASGIApp] | None = None,
    sse: bool = False,
) -> AsyncIterator[str]:
    """Serve `mcp` over Streamable HTTP, or over the older SSE transport."""

    mcp.settings.json_response = True
    app = mcp.sse_app() if sse else mcp.streamable_http_app()
    served = app if headers is None else _AuthRecordingApp(app, headers)
    if wrap is not None:
        served = wrap(served)
    async with _serving(served, "sse" if sse else "mcp") as url:
        yield url


@asynccontextmanager
async def running_unauthorized_http_server(
    requests: list[str | None],
) -> AsyncIterator[str]:
    """Serve an HTTP endpoint that answers every request 401."""

    async with _serving(_UnauthorizedApp(requests)) as url:
        yield url


@asynccontextmanager
async def _serving(served: ASGIApp, path: str = "mcp") -> AsyncIterator[str]:
    ready = anyio.Event()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        server = _McpServer(
            uvicorn.Config(served, log_level="critical", timeout_graceful_shutdown=1),
            ready,
        )
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(server.serve, [listener])
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await ready.wait()
                yield f"http://127.0.0.1:{port}/{path}"
            finally:
                server.should_exit = True
