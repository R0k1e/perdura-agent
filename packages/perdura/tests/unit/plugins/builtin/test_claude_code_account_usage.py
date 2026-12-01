"""Optional profile unavailability cannot hide an unexpected profile defect."""

from pathlib import Path

import httpx
import pytest
from perdura.abi.plugin.provider import ProviderAccountUsageRequest
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.claude_code_provider import account_usage
from perdura.plugins.builtin.claude_code_provider.credentials import (
    ClaudeCodeCredentialResolver,
)


@pytest.mark.parametrize("profile_unavailable", [True, False])
def test_usage_retains_known_unavailability_and_exposes_unexpected_faults(
    monkeypatch: pytest.MonkeyPatch, profile_unavailable: bool
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/profile"):
            if profile_unavailable:
                raise httpx.ConnectError("profile unavailable", request=request)
            raise RuntimeError("profile implementation failed")
        return httpx.Response(200, json={"five_hour": {"utilization": 25}})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-token")
    monkeypatch.setattr(
        account_usage, "host_configured_blocking_client", lambda *args, **kwargs: client
    )
    result = account_usage.fetch_claude_code_account_usage(
        host_configured_egress,
        ProviderAccountUsageRequest(provider="claude-code"),
        credentials=ClaudeCodeCredentialResolver(),
    )
    if profile_unavailable:
        assert result.snapshot is not None
        assert result.snapshot.windows[0].used_percent == 25
    else:
        assert result.error == "profile implementation failed"


@pytest.mark.parametrize("environment_token", [None, "environment-token"])
def test_usage_uses_the_same_selected_credentials_as_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment_token: str | None
) -> None:
    selected_auth = tmp_path / "selected-token"
    selected_auth.write_text("configured-token", encoding="utf-8")
    if environment_token is None:
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", environment_token)
    credentials = ClaudeCodeCredentialResolver()
    expected_token = credentials.resolve_access_token(selected_auth)
    headers_seen: list[dict[str, str]] = []

    def client_for_usage(egress, base_url, *, headers):
        del egress, base_url
        headers_seen.append(headers)
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"five_hour": {"utilization": 25}}
                )
            )
        )

    monkeypatch.setattr(
        account_usage, "host_configured_blocking_client", client_for_usage
    )
    result = account_usage.fetch_claude_code_account_usage(
        host_configured_egress,
        ProviderAccountUsageRequest(
            provider="claude-code", auth_file=str(selected_auth)
        ),
        credentials=credentials,
    )
    assert result.error is None
    assert result.snapshot is not None
    assert headers_seen[0]["Authorization"] == f"Bearer {expected_token}"


def test_usage_does_not_fall_back_when_selected_auth_file_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    result = account_usage.fetch_claude_code_account_usage(
        host_configured_egress,
        ProviderAccountUsageRequest(
            provider="claude-code", auth_file=str(tmp_path / "missing")
        ),
        credentials=ClaudeCodeCredentialResolver(),
    )
    assert result.snapshot is None
    assert result.error is not None
