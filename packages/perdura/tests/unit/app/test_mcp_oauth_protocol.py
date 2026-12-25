from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
from perdura.app.mcp_oauth_protocol import (
    AuthorizationServerMetadata,
    ClientRegistration,
    MetadataDiscoveryMethod,
    build_authorization_request,
    build_token_request,
    metadata_discovery_candidates,
    parse_protected_resource_metadata_challenge,
    union_scopes,
    validate_callback_issuer,
)


def test_resource_metadata_challenge_is_parsed_without_guessing_an_issuer() -> None:
    challenge = (
        'Bearer realm="mcp", '
        'resource="https://mcp.example.test/mcp", '
        'resource_metadata="https://mcp.example.test/.well-known/oauth-protected-resource"'
    )

    result = parse_protected_resource_metadata_challenge(challenge)

    assert result.resource == "https://mcp.example.test/mcp"
    assert result.resource_metadata == (
        "https://mcp.example.test/.well-known/oauth-protected-resource"
    )


def test_malformed_resource_metadata_challenge_is_rejected() -> None:
    with pytest.raises(ValueError, match="resource_metadata"):
        parse_protected_resource_metadata_challenge("Bearer realm=mcp")


def test_metadata_discovery_supports_rfc8414_and_oidc() -> None:
    candidates = metadata_discovery_candidates("https://issuer.example.test/oauth")

    assert candidates == (
        (
            MetadataDiscoveryMethod.RFC8414,
            "https://issuer.example.test/.well-known/oauth-authorization-server/oauth",
        ),
        (
            MetadataDiscoveryMethod.OPENID_CONFIGURATION,
            "https://issuer.example.test/oauth/.well-known/openid-configuration",
        ),
    )


def test_authorization_request_contains_pkce_state_and_resource() -> None:
    metadata = AuthorizationServerMetadata(
        issuer="https://issuer.example.test",
        authorization_endpoint="https://issuer.example.test/authorize",
        token_endpoint="https://issuer.example.test/token",
    )
    client = ClientRegistration(client_id="client-123")

    request = build_authorization_request(
        metadata=metadata,
        client=client,
        resource="https://mcp.example.test/mcp",
        state="state-123",
        code_challenge="challenge-123",
        scopes=("issues:read",),
        redirect_uri="http://127.0.0.1:8420/mcp/oauth/callback",
    )

    query = parse_qs(urlsplit(request.url).query)
    assert query["response_type"] == ["code"]
    assert query["client_id"] == ["client-123"]
    assert query["resource"] == ["https://mcp.example.test/mcp"]
    assert query["state"] == ["state-123"]
    assert query["code_challenge"] == ["challenge-123"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["scope"] == ["issues:read"]


def test_token_request_contains_verifier_and_resource() -> None:
    metadata = AuthorizationServerMetadata(
        issuer="https://issuer.example.test",
        authorization_endpoint="https://issuer.example.test/authorize",
        token_endpoint="https://issuer.example.test/token",
    )
    client = ClientRegistration(client_id="client-123")

    request = build_token_request(
        metadata=metadata,
        client=client,
        resource="https://mcp.example.test/mcp",
        code="code-123",
        code_verifier="verifier-123",
        redirect_uri="http://127.0.0.1:8420/mcp/oauth/callback",
    )

    assert request.url == metadata.token_endpoint
    assert request.form == {
        "grant_type": "authorization_code",
        "code": "code-123",
        "client_id": "client-123",
        "redirect_uri": "http://127.0.0.1:8420/mcp/oauth/callback",
        "code_verifier": "verifier-123",
        "resource": "https://mcp.example.test/mcp",
    }


def test_callback_issuer_is_required_for_success_and_error() -> None:
    assert (
        validate_callback_issuer(
            expected_issuer="https://issuer.example.test",
            callback_issuer="https://issuer.example.test",
        )
        is None
    )
    with pytest.raises(ValueError, match="issuer"):
        validate_callback_issuer(
            expected_issuer="https://issuer.example.test",
            callback_issuer=None,
        )
    with pytest.raises(ValueError, match="issuer"):
        validate_callback_issuer(
            expected_issuer="https://issuer.example.test",
            callback_issuer="https://other.example.test",
        )


def test_scope_step_up_is_a_sorted_set_union() -> None:
    assert union_scopes(
        ("teams:read", "issues:read"), ("issues:read", "users:read")
    ) == (
        "issues:read",
        "teams:read",
        "users:read",
    )
