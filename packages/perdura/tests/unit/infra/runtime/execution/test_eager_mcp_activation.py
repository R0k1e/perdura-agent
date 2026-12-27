"""Configuration of MCP servers connected before a Context's first code."""

from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.mcp_oauth import (
    McpOAuthAuthorizationRequired,
    McpOAuthTransportAuthorization,
)
from perdura.abi.plugin.runtime_settings import McpTransport
from perdura.infra.runtime.execution.eager_mcp_activation import (
    mcp_connected_ahead_lines,
    mcp_servers_connected_ahead,
)
from pydantic import ValidationError


@dataclass
class _McpConfigService:
    payload: dict[str, object]

    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        assert name == "tool-mcp"
        return self.payload

    def read_secret_values(self) -> dict[str, str]:
        return {}


def _config(
    *, eager: bool = True, servers: tuple[str, ...] = ("release",)
) -> _McpConfigService:
    return _McpConfigService(
        {
            "servers": [
                {"name": name, "command": "stub", "args": [], "env": {}}
                for name in servers
            ],
            "credentials": [],
            "mcp_eager_activation": eager,
        }
    )


def test_disabled_flag_selects_no_servers_to_connect() -> None:
    assert mcp_servers_connected_ahead(_config(eager=False)) == {}


def test_no_configured_servers_selects_none() -> None:
    assert mcp_servers_connected_ahead(_config(servers=())) == {}


@pytest.mark.parametrize(
    ("name", "expected"),
    (
        ("release", "mcp_release"),
        ("my-server", "mcp_my_server"),
        ("2fast", "mcp__2fast"),
    ),
)
def test_mcp_public_name_sanitizes_server_names(name: str, expected: str) -> None:
    assert mcp_servers_connected_ahead(_config(servers=(name,))) == {expected: name}


def test_invalid_server_name_is_rejected_before_connecting() -> None:
    with pytest.raises(ValidationError):
        mcp_servers_connected_ahead(_config(servers=("linear/cloud",)))


def test_a_stated_unusable_auth_header_is_rejected_by_transport_authorization() -> None:
    with pytest.raises(McpOAuthAuthorizationRequired):
        McpOAuthTransportAuthorization.require_bearer_header(
            connect_id="release",
            transport=McpTransport.STREAMABLE_HTTP,
            headers={"Authorization": "Basic fixture"},
            credential_required=False,
        )


@pytest.mark.anyio
async def test_mcp_connected_ahead_lines_state_every_connection_outcome(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        servers = {
            "mcp_pending": "pending",
            "mcp_opening": "opening",
            "mcp_ready": "ready",
            "mcp_denied": "denied",
        }
        claim = await context.runs("code")
        await context.calls(claim, "mcp.connect", {"connect_id": "opening"})
        ready = await context.calls(claim, "mcp.connect", {"connect_id": "ready"})
        await context.returns(ready, {"session_id": "sess-1"})
        denied = await context.calls(claim, "mcp.connect", {"connect_id": "denied"})
        await context.breaks(denied, outcome=OperationOutcome.FAILED)

        lines = await context.read(
            lambda rows: mcp_connected_ahead_lines(rows, servers)
        )
    finally:
        await context.close()

    assert tuple(line.text for line in lines) == (
        "mcp_pending: MCP server 'pending', connects when this Agent's code first runs",
        "mcp_opening: MCP server 'opening', connecting",
        "mcp_ready: MCP server 'ready', connected",
        "mcp_denied: MCP server 'denied', did not connect: The call broke. "
        "`mcp_denied = await mcp.connect('denied')` tries again",
    )
