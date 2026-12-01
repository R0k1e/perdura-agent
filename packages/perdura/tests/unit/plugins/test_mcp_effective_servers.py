"""Whether an effective MCP server can be called is one answer, however it is asked."""

from __future__ import annotations

from pathlib import Path

import pytest
from perdura.abi.plugin.mcp_oauth import McpOAuthTransportAuthorization
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.runtime_settings import (
    McpPackageServer,
    MCPServerConfig,
    McpServerDeclaration,
    MCPTextValue,
    McpTransport,
)
from perdura.abi.plugin.security import (
    NamedSecretBindings,
    OpaqueSecretRef,
    SecretBindingMetadata,
)
from perdura.app.plugin_host.deferred_bindings import DeferredMcpReader
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.app.plugin_host.secret_resolver import secret_resolver_from_mapping
from perdura.plugins.builtin.mcp.runtime_settings import read_effective_mcp_servers
from perdura.primitive.identities import ContextId, SecretBindingId, SecretName

_URL = "https://mcp.example.test/mcp"


def _service(
    servers: tuple[MCPServerConfig, ...], secrets: dict[str, str] | None = None
) -> ProjectedRuntimeConfigService:
    return ProjectedRuntimeConfigService(
        payload={"servers": [server.model_dump(mode="json") for server in servers]},
        secret_value_reader=lambda: {} if secrets is None else secrets,
    )


def _remote(name: str, authorization: MCPTextValue | OpaqueSecretRef | None):
    return MCPServerConfig(
        name=name,
        transport=McpTransport.STREAMABLE_HTTP,
        url=_URL,
        description=f"{name} server",
        headers={} if authorization is None else {"Authorization": authorization},
    )


@pytest.mark.parametrize(
    ("headers", "credential_required", "expected"),
    [
        ({}, True, False),
        ({}, False, True),
        ({"Authorization": "Bearer token"}, True, True),
        ({"authorization": "Bearer token"}, False, True),
        ({"Authorization": "Basic abc"}, False, False),
        ({"Authorization": "Bearer "}, False, False),
    ],
)
def test_the_predicate_judges_a_stated_or_owed_credential(
    headers: dict[str, str], credential_required: bool, expected: bool
) -> None:
    assert (
        McpOAuthTransportAuthorization.is_authorized(
            connect_id="crm",
            transport=McpTransport.STREAMABLE_HTTP,
            headers=headers,
            credential_required=credential_required,
        )
        is expected
    )


def test_a_stdio_server_needs_no_credential() -> None:
    assert McpOAuthTransportAuthorization.is_authorized(
        connect_id="notes",
        transport=McpTransport.STDIO,
        headers={},
        credential_required=False,
    )


def test_listing_checks_binding_presence_without_reading_secret_values() -> None:
    service = _service(
        (
            _remote("ready", OpaqueSecretRef(name="READY")),
            _remote("bare", OpaqueSecretRef(name="BARE")),
            _remote("text", MCPTextValue(value="Bearer t")),
            _remote("none", None),
        ),
        {"READY": "Bearer secret", "BARE": "secret"},
    )

    def forbidden_values():
        raise AssertionError("Metadata listing must not read credential values")

    service = ProjectedRuntimeConfigService(
        payload=service.read_plugin_config_payload("tool-mcp"),
        secret_value_reader=forbidden_values,
    )
    bindings = secret_resolver_from_mapping(
        {"READY": "Bearer secret", "BARE": "secret"},
        bindings={
            name: SecretBindingMetadata(
                name=SecretName(name),
                owner=IMProfileOwner.instance(),
                binding_identity=SecretBindingId(identity),
            )
            for name, identity in (
                ("READY", "ready-fixture-lifetime"),
                ("BARE", "bare-fixture-lifetime"),
            )
        },
    )
    listed = {
        server.connect_id: server.can_be_called
        for server in read_effective_mcp_servers(
            service,
            (),
            secret_bindings=bindings,
        )
    }

    assert listed == {"ready": True, "bare": True, "text": True, "none": True}


def test_a_package_http_server_without_its_grant_is_not_callable(
    tmp_path: Path,
) -> None:
    package_server = McpPackageServer(
        plugin_name="connector",
        declaration=McpServerDeclaration(
            key="cloud", type=McpTransport.STREAMABLE_HTTP, url=_URL
        ),
        package_root=tmp_path,
        data_root=tmp_path,
        owner=IMProfileOwner.context(ContextId("effective-server-context")),
    )
    service = _service(())

    listed = read_effective_mcp_servers(
        service,
        (package_server,),
        secret_bindings=secret_resolver_from_mapping({}),
    )

    assert [(server.connect_id, server.can_be_called) for server in listed] == [
        ("connector/cloud", False)
    ]


def test_deferred_reader_uses_canonical_metadata_without_secret_values(tmp_path):
    package = PluginModulePackage(
        name="tool-mcp", content_digest="a" * 64, root=tmp_path
    )
    reference = PluginCallableReference(
        module="runtime_settings", attribute="read_effective_mcp_servers"
    )
    acquisitions = []

    def acquire(actual_package, actual_reference):
        acquisitions.append((actual_package, actual_reference))
        return read_effective_mcp_servers

    def forbidden_values():
        raise AssertionError("Deferred MCP metadata cannot read secret values")

    server = _remote("ready", OpaqueSecretRef(name="api"))
    service = ProjectedRuntimeConfigService(
        payload={"servers": [server.model_dump(mode="json")]},
        secret_value_reader=forbidden_values,
    )
    bindings = NamedSecretBindings(
        {
            "api": SecretBindingMetadata(
                name=SecretName("api"),
                owner=IMProfileOwner.instance(),
                binding_identity=SecretBindingId("deferred-mcp-fixture-lifetime"),
            )
        }
    )
    reader = DeferredMcpReader(package, reference, acquire)
    listed = reader(service, (), secret_bindings=bindings)
    assert acquisitions == [(package, reference)]
    assert isinstance(listed, tuple)
    assert [(item.connect_id, item.can_be_called) for item in listed] == [
        ("ready", True)
    ]


@pytest.mark.parametrize(
    ("result", "message"),
    [([], "must return a tuple"), (("wrong-row",), "must return EffectiveMcpServer")],
)
def test_deferred_reader_preserves_returned_tuple_and_row_validation(
    tmp_path, result, message
):
    package = PluginModulePackage(
        name="tool-mcp", content_digest="a" * 64, root=tmp_path
    )
    reference = PluginCallableReference(
        module="runtime_settings", attribute="read_effective_mcp_servers"
    )

    def invalid_reader(_service, _packages, *, secret_bindings):
        assert isinstance(secret_bindings, NamedSecretBindings)
        return result

    reader = DeferredMcpReader(
        package, reference, lambda _package, _reference: invalid_reader
    )
    with pytest.raises(TypeError, match=message):
        reader(_service(()), (), secret_bindings=NamedSecretBindings({}))
