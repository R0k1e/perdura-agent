from __future__ import annotations

from perdura.abi.plugin.runtime_settings import (
    MCPServerConfig,
    MCPTextValue,
    McpTransport,
)
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.plugin_host.secret_resolver import secret_resolver_from_mapping
from perdura.plugins.builtin.mcp.config_models import MCPServerStatus
from perdura.plugins.builtin.mcp.runtime_settings import (
    mcp_server_status,
    read_resolved_mcp_runtime_settings,
    resolve_mcp_runtime_servers,
)


class _RuntimeConfig:
    def __init__(self, secret_values: dict[str, str]) -> None:
        self._secret_values = secret_values

    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        assert name == "tool-mcp"
        return {
            "servers": [
                {
                    "name": "search",
                    "command": "mcp-search",
                    "args": [],
                    "env": {
                        "API_KEY": OpaqueSecretRef(name="SEARCH_KEY").model_dump(
                            mode="json"
                        ),
                        "REGION": MCPTextValue(value="eu").model_dump(mode="json"),
                    },
                }
            ]
        }

    def read_secret_values(self) -> dict[str, str]:
        return dict(self._secret_values)


def test_mcp_runtime_resolves_opaque_references_only_at_step_boundary() -> None:
    values = {"SEARCH_KEY": "secret-value"}  # pragma: allowlist secret
    (server,) = read_resolved_mcp_runtime_settings(
        _RuntimeConfig(values),
        secret_resolver=secret_resolver_from_mapping(values),
    )

    assert server.env == {  # pragma: allowlist secret
        "API_KEY": "secret-value",  # pragma: allowlist secret
        "REGION": "eu",
    }


def test_a_secret_the_owner_does_not_bind_leaves_only_that_server_unauthorized() -> (
    None
):
    def server(name: str, secret: str) -> MCPServerConfig:
        return MCPServerConfig(
            name=name,
            transport=McpTransport.STREAMABLE_HTTP,
            url=f"https://{name}.example/mcp",
            headers={"Authorization": OpaqueSecretRef(name=secret)},
            connect_timeout_ms=1000,
        )

    bound, unbound = resolve_mcp_runtime_servers(
        (server("bound", "present"), server("unbound", "absent")),
        (),
        (),
        secret_resolver_from_mapping({"present": "Bearer token"}),
    )

    assert mcp_server_status(bound) is MCPServerStatus.AVAILABLE
    assert mcp_server_status(unbound) is MCPServerStatus.NEEDS_AUTHORIZATION
    assert unbound.headers == {}


def test_a_stored_token_without_a_scheme_is_sent_as_a_bearer_token() -> None:
    """A sign-in stores the bare token; a person may store the whole header."""

    def authorization(stored: str) -> str:
        [server] = resolve_mcp_runtime_servers(
            (
                MCPServerConfig(
                    name="reviews",
                    transport=McpTransport.STREAMABLE_HTTP,
                    url="https://reviews.example/mcp",
                    headers={"Authorization": OpaqueSecretRef(name="stored")},
                    connect_timeout_ms=1000,
                ),
            ),
            (),
            (),
            secret_resolver_from_mapping({"stored": stored}),
        )
        return server.headers["Authorization"]

    assert authorization("token") == "Bearer token"
    assert authorization("Bearer token") == "Bearer token"
    assert authorization("Basic pair") == "Basic pair"
