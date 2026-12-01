"""Opaque MCP URI values cannot alter the prepared public transport target."""

from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from perdura.abi.plugin.mcp_endpoint import (
    materialize_mcp_http_endpoint,
    prepare_mcp_http_endpoint,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.runtime_settings import (
    MCPServerConfig,
    MCPTextValue,
    McpTransport,
    McpUrlUserinfo,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import OpaqueSecretRef, SecretBindingMetadata
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    SecretBindingId,
    SecretName,
)

_INSTANCE = InstanceId("instance")


def test_secret_object_and_reference_follow_the_named_storage_key_spelling() -> None:
    owner = IMProfileOwner.instance()
    binding_id = SecretBindingId("canonical-key-binding")
    assert secret_binding_object(
        _INSTANCE,
        SecretBindingMetadata(
            name=SecretName(" key "), owner=owner, binding_identity=binding_id
        ),
    ) == secret_binding_object(
        _INSTANCE,
        SecretBindingMetadata(
            name=SecretName("key"), owner=owner, binding_identity=binding_id
        ),
    )
    assert OpaqueSecretRef(name=" key ").name == "key"


def test_config_publication_validates_classification_and_removes_marked_raw_values() -> (
    None
):
    with pytest.raises(ValueError) as caught:
        MCPServerConfig(
            name="server",
            transport=McpTransport.STREAMABLE_HTTP,
            url="https://example.test/mcp?token=private-probe",
        )
    assert "private-probe" not in str(caught.value)
    config = MCPServerConfig(
        name="server",
        transport=McpTransport.STREAMABLE_HTTP,
        url="https://example.test/mcp?route=public&token=private-probe",
        query_credentials={"token": OpaqueSecretRef(name="api")},
    )
    assert "private-probe" not in config.model_dump_json()
    assert config.url == "https://example.test:443/mcp?route=public&token="


def test_uri_components_encode_credentials_without_changing_public_target() -> None:
    reads = []
    credential = "a&extra=1/#@elsewhere.test"

    def read(name: str) -> str:
        reads.append(name)
        return credential

    binding = SecretBindingMetadata(
        name=SecretName("api"),
        owner=IMProfileOwner.instance(),
        binding_identity=SecretBindingId("uri-credential-binding"),
    )
    resolver = SecretResolver(
        read, binding_metadata=lambda name: binding if name == binding.name else None
    )
    endpoint = prepare_mcp_http_endpoint(
        "HTTPS://BÜCHER.Example:443/mcp?mode=first&credential=discard-this&mode=second",
        query_credentials={"credential": OpaqueSecretRef(name="api")},
        userinfo=McpUrlUserinfo(
            username=MCPTextValue(value="user"), password=OpaqueSecretRef(name="api")
        ),
        instance_id=_INSTANCE,
        resolver=resolver,
    )
    assert reads == []
    assert "discard-this" not in endpoint.identity
    assert credential not in endpoint.identity
    assert "credential=&mode=second" in endpoint.declared_url
    request = httpx.Request(
        "POST", materialize_mcp_http_endpoint(endpoint, resolver=resolver).url
    )
    assert request.url.raw_host == b"xn--bcher-kva.example"
    assert request.url.path == "/mcp"
    assert parse_qsl(request.url.query.decode()) == [
        ("mode", "first"),
        ("credential", credential),
        ("mode", "second"),
    ]
    assert request.url.password == credential
    assert len(endpoint.requirements) == 1


def test_public_query_order_and_duplicates_remain_endpoint_distinctions() -> None:
    def endpoint(query: str):
        return prepare_mcp_http_endpoint(
            f"https://example.test/mcp?{query}",
            query_credentials={},
            userinfo=None,
            instance_id=_INSTANCE,
            resolver=None,
        )

    first = endpoint("x=first&x=second&&flag")
    assert first.identity != endpoint("x=second&x=first&&flag").identity
    assert urlsplit(materialize_mcp_http_endpoint(first, resolver=None).url).query == (
        "x=first&x=second&&flag"
    )


@pytest.mark.parametrize(
    "url",
    (
        "https://example.test/mcp?token=private-probe",
        "https://user:private-probe@example.test/mcp",
    ),
)
def test_unclassified_uri_credentials_refuse_without_echoing_url(url: str) -> None:
    with pytest.raises(ValueError) as caught:
        prepare_mcp_http_endpoint(
            url,
            query_credentials=None,
            userinfo=None,
            instance_id=_INSTANCE,
            resolver=None,
        )
    assert "private-probe" not in str(caught.value)
    assert url not in str(caught.value)


def test_value_rotation_retains_identity_and_owner_rebinding_refuses() -> None:
    values = {"api": "first"}
    binding = SecretBindingMetadata(
        name=SecretName("api"),
        owner=IMProfileOwner.instance(),
        binding_identity=SecretBindingId("original-api-binding"),
    )
    resolver = SecretResolver(
        values.get,
        binding_metadata=lambda name: binding if name == binding.name else None,
    )

    def endpoint():
        return prepare_mcp_http_endpoint(
            "https://example.test/mcp?token=",
            query_credentials={"token": OpaqueSecretRef(name="api")},
            userinfo=None,
            instance_id=_INSTANCE,
            resolver=resolver,
        )

    admitted = endpoint()
    values["api"] = "second"
    assert endpoint().identity == admitted.identity
    assert materialize_mcp_http_endpoint(admitted, resolver=resolver).url.endswith(
        "token=second"
    )
    binding = SecretBindingMetadata(
        name=SecretName("api"),
        owner=IMProfileOwner.context(ContextId("different-owner")),
        binding_identity=SecretBindingId("rebound-api-binding"),
    )
    with pytest.raises(PermissionError, match="binding changed"):
        materialize_mcp_http_endpoint(admitted, resolver=resolver)
