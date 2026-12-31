from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.builtin_plugins import builtin_implementations
from helpers.granted_objects import granted
from helpers.mcp_sessions import invoke_prepared_mcp
from helpers.secret_resolver import secret_resolver_from_mapping
from perdura.abi.plugin.mcp_oauth import (
    McpOAuthAuthorizationRequired,
    McpOAuthTransportAuthorization,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.runtime_settings import (
    McpCredentialBinding,
    McpPackageServer,
    McpServerDeclaration,
    McpTransport,
)
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.plugins.builtin.mcp.driver import (
    MCPDriver,
    MCPSessionClosed,
    MCPSessionResource,
)
from perdura.plugins.builtin.mcp.runtime_settings import resolve_mcp_runtime_servers
from perdura.primitive.identities import ContextId, SecretBindingId, SecretName


def test_stdio_does_not_enter_oauth_header_gate() -> None:
    McpOAuthTransportAuthorization.require_bearer_header(
        connect_id="local/tools",
        transport=McpTransport.STDIO,
        headers={},
        credential_required=True,
    )


@pytest.mark.parametrize(
    "transport",
    (McpTransport.STREAMABLE_HTTP, McpTransport.SSE),
)
def test_a_remote_server_owing_a_credential_requires_its_bearer_header(
    transport: McpTransport,
) -> None:
    with pytest.raises(
        McpOAuthAuthorizationRequired,
        match="connect_id='linear/cloud'",
    ):
        McpOAuthTransportAuthorization.require_bearer_header(
            connect_id="linear/cloud",
            transport=transport,
            headers={},
            credential_required=True,
        )


def test_remote_transport_accepts_header_from_builtin_mcp_credential_resolver() -> None:
    McpOAuthTransportAuthorization.require_bearer_header(
        connect_id="linear/cloud",
        transport=McpTransport.STREAMABLE_HTTP,
        headers={"Authorization": "Bearer resolved-by-tool-mcp"},
        credential_required=True,
    )


def test_package_oauth_secret_is_materialized_as_a_bearer_header() -> None:
    resolved = resolve_mcp_runtime_servers(
        (),
        (
            McpPackageServer(
                plugin_name="linear",
                declaration=McpServerDeclaration(
                    key="cloud",
                    type=McpTransport.STREAMABLE_HTTP,
                    url="https://mcp.linear.example/mcp",
                ),
                package_root=Path(__file__).resolve().parent,
                data_root=Path(__file__).resolve().parent,
                owner=IMProfileOwner.context(ContextId("context-1")),
            ),
        ),
        (
            McpCredentialBinding(
                connect_id="linear/cloud",
                headers={
                    "Authorization": {
                        "kind": "opaque_secret_ref",
                        "name": "linear-access",
                    }
                },
            ),
        ),
        secret_resolver_from_mapping(
            {"linear-access": "linear-access-token"},
            bindings={
                "linear-access": SecretBindingMetadata(
                    name=SecretName("linear-access"),
                    owner=IMProfileOwner.instance(),
                    binding_identity=SecretBindingId("linear-fixture-lifetime"),
                )
            },
        ),
    )

    assert resolved[0].headers == {"Authorization": "Bearer linear-access-token"}


def test_unauthorized_http_response_is_the_public_needs_authorization_failure() -> None:
    with pytest.raises(
        McpOAuthAuthorizationRequired,
        match="status='needs_authorization'",
    ):
        McpOAuthTransportAuthorization.raise_for_status(
            connect_id="linear/cloud",
            status_code=401,
        )


def _remote_context(headers: dict[str, str]) -> MagicMock:
    service = ProjectedRuntimeConfigService(
        payload={"servers": [], "credentials": []}, secret_value_reader=lambda: {}
    )
    package = McpPackageServer(
        plugin_name="linear",
        declaration=McpServerDeclaration(
            key="cloud",
            type=McpTransport.STREAMABLE_HTTP,
            url="https://mcp.linear.example/mcp",
            headers=headers,
        ),
        package_root=Path(__file__).resolve().parent,
        data_root=Path(__file__).resolve().parent,
        owner=IMProfileOwner.context(ContextId("context-1")),
    )
    context = MagicMock(
        instance_id="instance-mcp",
        run_id="run-1",
        context_id="context-1",
        require_permissions=AsyncMock(
            side_effect=lambda requirements, **_: granted(requirements)
        ),
    )
    context.resolve_runtime_config = AsyncMock(return_value=service)
    context.resolve_package_mcp_servers = AsyncMock(return_value=(package,))
    return context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "payload"),
    (
        ("mcp.connect", {"connect_id": "linear/cloud"}),
        (
            "mcp.list",
            {"server_name": "linear/cloud", "session_id": "session-1"},
        ),
        (
            "mcp.call",
            {
                "server_name": "linear/cloud",
                "session_id": "session-1",
                "tool": "list_issues",
                "arguments": {},
            },
        ),
    ),
)
async def test_driver_connect_list_call_gate_remote_session_before_http_open(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    payload: dict[str, object],
) -> None:
    context = _remote_context({})
    driver = MCPDriver(implementations=builtin_implementations("tool-mcp"))
    opened = AsyncMock()
    monkeypatch.setattr(MCPSessionResource, "open", opened)
    registration = next(item for item in driver.ops() if item.name == operation)

    if operation == "mcp.connect":
        with pytest.raises(McpOAuthAuthorizationRequired) as refused:
            await invoke_prepared_mcp(registration, payload, context)
        assert refused.value.connect_id == "linear/cloud"
    else:
        with pytest.raises(MCPSessionClosed):
            await invoke_prepared_mcp(registration, payload, context)

    opened.assert_not_awaited()
