from __future__ import annotations

from pathlib import Path

import pytest
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.mcp_oauth_use_cases import McpOAuthGrant
from perdura.infra.persistence.security.mcp_oauth_state import (
    JsonFileMcpOAuthStateStore,
)


def test_attempt_is_persistent_single_use_and_issuer_bound(tmp_path: Path) -> None:
    now = [100.0]
    store = JsonFileMcpOAuthStateStore(tmp_path / "oauth.json", clock=lambda: now[0])
    attempt = store.begin_attempt(
        connect_id="linear/cloud",
        resource="https://mcp.example.test/mcp",
        issuer="https://issuer.example.test",
        client_id="client",
        scopes=("issues:read",),
        code_verifier="verifier",
    )

    reopened = JsonFileMcpOAuthStateStore(tmp_path / "oauth.json", clock=lambda: now[0])
    consumed = reopened.consume_attempt(
        state=attempt.state,
        issuer="https://issuer.example.test",
    )
    assert consumed.code_verifier == "verifier"
    with pytest.raises(ValueError, match="unknown or expired"):
        reopened.consume_attempt(
            state=attempt.state,
            issuer="https://issuer.example.test",
        )


def test_attempt_expiry_and_issuer_mismatch_do_not_consume(tmp_path: Path) -> None:
    now = [100.0]
    store = JsonFileMcpOAuthStateStore(
        tmp_path / "oauth.json",
        clock=lambda: now[0],
        attempt_ttl_seconds=10.0,
    )
    attempt = store.begin_attempt(
        connect_id="linear/cloud",
        resource="https://mcp.example.test/mcp",
        issuer="https://issuer.example.test",
        client_id="client",
        scopes=(),
        code_verifier="verifier",
    )
    with pytest.raises(ValueError, match="issuer mismatch"):
        store.consume_attempt(state=attempt.state, issuer="https://evil.example.test")
    now[0] = 111.0
    with pytest.raises(ValueError, match="unknown or expired"):
        store.consume_attempt(
            state=attempt.state,
            issuer="https://issuer.example.test",
        )


def test_grant_persists_only_opaque_secret_references(tmp_path: Path) -> None:
    store = JsonFileMcpOAuthStateStore(tmp_path / "oauth.json", clock=lambda: 100.0)
    grant = McpOAuthGrant(
        connect_id="linear/cloud",
        resource="https://mcp.example.test/mcp",
        issuer="https://issuer.example.test",
        client_id="client",
        access_token=OpaqueSecretRef(name="mcp-oauth-linear-cloud-access"),
        refresh_token=OpaqueSecretRef(name="mcp-oauth-linear-cloud-refresh"),
    )

    store.save_grant(grant)

    assert store.grant("linear/cloud") == grant
    _value_to_redact_1 = "access-token"
    assert _value_to_redact_1 not in (tmp_path / "oauth.json").read_text(
        encoding="utf-8"
    )
    assert "mcp-oauth-linear-cloud-access" in (tmp_path / "oauth.json").read_text(
        encoding="utf-8"
    )
