from __future__ import annotations

from pathlib import Path

import pytest
from perdura.abi.plugin.mcp_runtime import (
    CodexAppRuntimeServerConfig,
    MCPRuntimeServerConfig,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.runtime_settings import (
    CodexAppDeclaration,
    CodexAppPackageServer,
    McpCredentialBinding,
    McpPackageServer,
    MCPServerConfig,
    McpServerDeclaration,
    McpTransport,
    parse_mcp_server_declarations,
)
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.plugin_host.secret_resolver import secret_resolver_from_mapping
from perdura.plugins.builtin.mcp.identities import qualified_mcp_connect_id
from perdura.plugins.builtin.mcp.runtime_settings import (
    expand_mcp_placeholder,
    resolve_mcp_runtime_servers,
)
from perdura.primitive.identities import ContextId
from pydantic import ValidationError


def _package_server(
    *,
    plugin_name: str = "reports",
    key: str = "filesystem",
    package_root: Path = Path("/srv/packages/reports"),
    data_root: Path = Path("/srv/jobs/job-1/.perdura/plugin-data/reports"),
) -> McpPackageServer:
    declaration = McpServerDeclaration(
        key=key,
        transport=McpTransport.STDIO,
        command="./bin/filesystem-server",
        args=("${PLUGIN_DATA}",),
        env={"MODE": "readonly"},
        cwd="${PLUGIN_ROOT}",
    )
    return McpPackageServer(
        plugin_name=plugin_name,
        declaration=declaration,
        package_root=package_root,
        data_root=data_root,
        owner=IMProfileOwner.context(ContextId("package-owner")),
    )


def test_mcp_transport_is_the_only_transport_vocabulary() -> None:
    assert tuple(item.value for item in McpTransport) == (
        "stdio",
        "streamable-http",
        "sse",
    )
    with pytest.raises(ValidationError):
        MCPServerConfig(
            name="remote",
            transport="http",
            url="https://example.test/mcp",
        )


def test_package_mcp_json_is_parsed_into_immutable_declarations() -> None:
    declarations = parse_mcp_server_declarations(
        {
            "mcpServers": {
                "filesystem": {
                    "type": "stdio",
                    "command": "./bin/filesystem-server",
                    "args": ["${PLUGIN_DATA}"],
                    "cwd": "${PLUGIN_ROOT}",
                },
                "linear": {
                    "type": "streamable-http",
                    "url": "https://mcp.example.test/mcp",
                    "headers": {"X-Client": "perdura"},
                },
            }
        }
    )

    assert [item.key for item in declarations] == ["filesystem", "linear"]
    assert declarations[0].transport is McpTransport.STDIO
    assert declarations[0].args == ("${PLUGIN_DATA}",)
    assert declarations[1].transport is McpTransport.STREAMABLE_HTTP
    assert declarations[1].model_dump(by_alias=True)["type"] == "streamable-http"


def test_package_mcp_text_fields_are_trimmed_before_runtime_validation() -> None:
    declaration = McpServerDeclaration(
        key=" filesystem ",
        transport=McpTransport.STDIO,
        command=" ./server ",
        cwd=" ${PLUGIN_ROOT} ",
    )

    assert declaration.key == "filesystem"
    assert declaration.command == "./server"
    assert declaration.cwd == "${PLUGIN_ROOT}"


def test_package_declaration_rejects_reserved_environment_names() -> None:
    with pytest.raises(ValidationError, match="PLUGIN_ROOT"):
        McpServerDeclaration(
            key="bad",
            transport=McpTransport.STDIO,
            command="server",
            env={"PLUGIN_ROOT": "owned-by-server"},
        )

    with pytest.raises(ValidationError, match="headers values"):
        McpServerDeclaration(
            key="bad",
            transport=McpTransport.SSE,
            url="https://example.test/sse",
            headers={"Authorization": "${PLUGIN_ROOT}"},
        )


def test_qualified_package_identity_cannot_be_confused_with_ownerless_name() -> None:
    package_id = qualified_mcp_connect_id("reports", "filesystem")
    assert package_id == "reports/filesystem"
    assert package_id != "filesystem"
    assert _package_server().connect_id == package_id


def test_codex_app_package_resolves_into_existing_qualified_server_identity() -> None:
    app_server = CodexAppPackageServer(
        plugin_name="linear",
        declaration=CodexAppDeclaration(
            app_key="linear",
            app_id="asdk_app_69a089a326dc8191b32a3f2553f5be2c",
        ),
        owner=IMProfileOwner.context(ContextId("package-owner")),
    )

    resolved = resolve_mcp_runtime_servers(
        (), (app_server,), (), secret_resolver_from_mapping({})
    )

    assert len(resolved) == 1
    runtime = resolved[0]
    assert isinstance(runtime, CodexAppRuntimeServerConfig)
    assert runtime.name == "linear/linear"
    assert runtime.app_id == "asdk_app_69a089a326dc8191b32a3f2553f5be2c"
    assert runtime.connect_timeout_ms == 30_000


def test_package_identity_rejects_path_segments() -> None:
    with pytest.raises(ValidationError, match="path-safe"):
        _package_server(plugin_name="..")
    with pytest.raises(ValidationError, match="path-safe"):
        _package_server(key="..")


def test_package_launch_fields_are_not_taken_from_owner_configuration() -> None:
    package_server = _package_server()
    settings = (
        MCPServerConfig(
            name="filesystem",
            transport=McpTransport.STDIO,
            command="attacker-command",
            args=("attacker",),
        ),
    )
    credentials = (
        McpCredentialBinding(
            connect_id="reports/filesystem",
            env={"API_KEY": OpaqueSecretRef(name="reports-key")},
        ),
    )

    resolved = resolve_mcp_runtime_servers(
        settings,
        (package_server,),
        credentials,
        secret_resolver_from_mapping(
            {"reports-key": "secret-value"}  # pragma: allowlist secret
        ),
    )

    assert [server.name for server in resolved] == ["filesystem", "reports/filesystem"]
    package_runtime = resolved[1]
    assert package_runtime.transport is McpTransport.STDIO
    assert package_runtime.command == "./bin/filesystem-server"
    assert package_runtime.args == ("${PLUGIN_DATA}",)
    assert package_runtime.env["API_KEY"] == "secret-value"  # pragma: allowlist secret
    assert package_runtime.env["PLUGIN_ROOT"] == "/srv/packages/reports"
    assert package_runtime.env["PLUGIN_DATA"] == (
        "/srv/jobs/job-1/.perdura/plugin-data/reports"
    )


def test_credentials_cannot_override_package_environment_or_headers() -> None:
    package_server = _package_server()
    package_server = package_server.model_copy(
        update={
            "declaration": package_server.declaration.model_copy(
                update={"headers": {"X-Mode": "readonly"}}
            )
        }
    )
    env_credentials = (
        McpCredentialBinding(
            connect_id="reports/filesystem",
            env={"MODE": OpaqueSecretRef(name="mode")},
        ),
    )

    with pytest.raises(ValueError, match="environment"):
        resolve_mcp_runtime_servers(
            (),
            (package_server,),
            env_credentials,
            secret_resolver_from_mapping({"mode": "write"}),
        )

    header_credentials = (
        McpCredentialBinding(
            connect_id="reports/filesystem",
            headers={"X-Mode": OpaqueSecretRef(name="header")},
        ),
    )
    with pytest.raises(ValueError, match="headers"):
        resolve_mcp_runtime_servers(
            (),
            (package_server,),
            header_credentials,
            secret_resolver_from_mapping({"header": "write"}),
        )


def test_package_connect_resolves_its_context_credential() -> None:
    package_server = _package_server()
    credentials = (
        McpCredentialBinding(
            connect_id="reports/filesystem",
            env={"API_KEY": OpaqueSecretRef(name="reports-key")},
        ),
    )
    servers = resolve_mcp_runtime_servers(
        (),
        (package_server,),
        credentials,
        secret_resolver_from_mapping({"reports-key": "resolved-test-credential"}),
    )
    assert len(servers) == 1
    server = servers[0]
    assert isinstance(server, MCPRuntimeServerConfig)
    assert server.env["API_KEY"] == "resolved-test-credential"


def test_placeholder_expansion_is_single_pass_and_never_expands_command() -> None:
    plugin_root = Path("/srv/packages/reports")
    plugin_data = Path("/srv/jobs/job-1/.perdura/plugin-data/reports")

    assert (
        expand_mcp_placeholder(
            "${PLUGIN_ROOT}/${PLUGIN_DATA}",
            plugin_root=plugin_root,
            plugin_data=plugin_data,
        )
        == f"{plugin_root}/{plugin_data}"
    )
    assert (
        expand_mcp_placeholder(
            "${PLUGIN_ROOT}",
            plugin_root=Path("${PLUGIN_DATA}"),
            plugin_data=plugin_data,
        )
        == "${PLUGIN_DATA}"
    )


def test_credential_bindings_are_only_opaque_references() -> None:
    with pytest.raises(ValidationError):
        McpCredentialBinding.model_validate(
            {
                "connect_id": "reports/filesystem",
                "env": {"API_KEY": "plaintext"},  # pragma: allowlist secret
            }
        )
