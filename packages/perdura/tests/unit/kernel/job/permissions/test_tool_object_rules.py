"""Agent MCP registrations validate the actual supported transport URL."""

import pytest
from perdura.abi.plugin.runtime_settings import (
    McpTransport,
    agent_registered_mcp_server,
)


@pytest.mark.parametrize(
    "url", ["file:///tmp/server.sock", "stdio://server", "ftp://example.com/mcp", "x"]
)
def test_a_registration_takes_only_an_http_url(url: str) -> None:
    with pytest.raises(ValueError):
        agent_registered_mcp_server("echo", url)


def test_a_registration_is_one_http_server_entry() -> None:
    entry = agent_registered_mcp_server("echo", "https://tools.example.com/mcp")

    assert (entry.name, entry.transport, entry.url, entry.command) == (
        "echo",
        McpTransport.STREAMABLE_HTTP,
        "https://tools.example.com:443/mcp",
        None,
    )
