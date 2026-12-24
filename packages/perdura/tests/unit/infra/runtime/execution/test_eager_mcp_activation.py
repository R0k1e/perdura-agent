"""Configuration of MCP servers connected before a Context's first code."""

from dataclasses import dataclass

import pytest
from perdura.infra.runtime.execution.eager_mcp_activation import (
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
