from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from perdura.abi.plugin.mcp_runtime import MCPRuntimeServerConfig
from perdura.abi.plugin.runtime_settings import McpTransport
from perdura.plugins.builtin.mcp.transports import (
    open_mcp_transport,
)


def _config(transport: McpTransport) -> MCPRuntimeServerConfig:
    return MCPRuntimeServerConfig(
        name="reports/filesystem",
        transport=transport,
        command="server" if transport is McpTransport.STDIO else None,
        args=("--stdio",) if transport is McpTransport.STDIO else (),
        env={"MODE": "readonly"},
        url=(
            "https://example.test/mcp"
            if transport is McpTransport.STREAMABLE_HTTP
            else "https://example.test/sse"
            if transport is McpTransport.SSE
            else None
        ),
        headers={"X-Client": "perdura"},
        cwd="/srv/package" if transport is McpTransport.STDIO else None,
        connect_timeout_ms=250,
    )


@pytest.mark.asyncio
async def test_stdio_transport_requires_the_host_process_authority() -> None:
    with pytest.raises(RuntimeError, match="Host CLI executor"):
        async with open_mcp_transport(_config(McpTransport.STDIO)):
            pytest.fail("stdio transport opened without a Host process authority")


@pytest.mark.asyncio
async def test_streamable_http_transport_uses_headers_and_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    @asynccontextmanager
    async def fake_http(
        url: str,
        *,
        http_client: object,
        terminate_on_close: bool,
    ) -> AsyncIterator[tuple[str, str, object]]:
        captured.update(
            url=url,
            http_client=http_client,
            terminate_on_close=terminate_on_close,
        )
        yield "read", "write", object()

    monkeypatch.setattr(
        "perdura.plugins.builtin.mcp.transports.streamable_http_client",
        fake_http,
    )

    async with open_mcp_transport(_config(McpTransport.STREAMABLE_HTTP)) as streams:
        assert streams.read_stream == "read"
        assert streams.write_stream == "write"

    assert captured["url"] == "https://example.test/mcp"
    client = captured["http_client"]
    assert client.headers["X-Client"] == "perdura"
    assert captured["terminate_on_close"] is True


@pytest.mark.asyncio
async def test_sse_transport_uses_the_sse_endpoint_and_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    @asynccontextmanager
    async def fake_sse(
        url: str,
        *,
        headers: dict[str, str],
        timeout: float,
        sse_read_timeout: float,
        auth: object,
        httpx_client_factory: object,
    ) -> AsyncIterator[tuple[str, str]]:
        captured.update(
            url=url,
            headers=headers,
            timeout=timeout,
            sse_read_timeout=sse_read_timeout,
            auth=auth,
        )
        yield "read", "write"

    monkeypatch.setattr(
        "perdura.plugins.builtin.mcp.transports.sse_client",
        fake_sse,
    )

    async with open_mcp_transport(_config(McpTransport.SSE)) as streams:
        assert streams.read_stream == "read"
        assert streams.write_stream == "write"

    assert captured == {
        "url": "https://example.test/sse",
        "headers": {"X-Client": "perdura"},
        "timeout": 0.25,
        "sse_read_timeout": 0.25,
        "auth": None,
    }
