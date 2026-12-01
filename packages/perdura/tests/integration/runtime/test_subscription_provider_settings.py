"""Subscription settings calls use a renewed CLI sign-in after a refusal."""

import json
from pathlib import Path

import httpx
import pytest
from perdura.abi.plugin.provider import (
    ModelListSource,
    ProviderAccountUsageRequest,
    ProviderModelListRequest,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.claude_code_provider.account_usage import (
    fetch_claude_code_account_usage,
)
from perdura.plugins.builtin.claude_code_provider.credentials import (
    ClaudeCodeCredentialResolver,
)
from perdura.plugins.builtin.claude_code_provider.model_discovery import (
    list_claude_code_models,
)
from perdura.plugins.builtin.openai_codex_provider.account_usage import (
    fetch_codex_account_usage,
)
from perdura.plugins.builtin.openai_codex_provider.model_discovery import (
    list_codex_models,
)

pytestmark = pytest.mark.contract_family("runtime.provider")


@pytest.mark.parametrize(
    ("provider", "refused_endpoint"),
    [
        ("claude-code", "models"),
        ("claude-code", "usage"),
        ("claude-code", "profile"),
        ("openai-codex", "models"),
        ("openai-codex", "usage"),
    ],
)
def test_subscription_settings_reread_the_cli_sign_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    refused_endpoint: str,
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.CLAUDE_CREDENTIALS_PATH",
        tmp_path / "absent.json",
    )
    codex_file = tmp_path / "auth.json"
    stored_token = "original-token"

    def write_codex_login(account: str) -> None:
        codex_file.write_text(
            json.dumps(
                {"tokens": {"access_token": stored_token, "account_id": account}}
            ),
            encoding="utf-8",
        )

    def read_keychain(service: str, account: str | None = None) -> str:
        del service, account
        return json.dumps({"claudeAiOauth": {"accessToken": stored_token}})

    write_codex_login("original-account")
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.read_macos_keychain_password",
        read_keychain,
    )
    requests: list[httpx.Request] = []

    def send(
        client: httpx.Client, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        del client, kwargs
        nonlocal stored_token
        requests.append(request)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == refused_endpoint and stored_token == "original-token":
            stored_token = "renewed-token"
            write_codex_login("renewed-account")
            return httpx.Response(401, request=request)
        payload = {
            ("claude-code", "models"): {"data": [{"id": "renewed-model"}]},
            ("claude-code", "usage"): {"five_hour": {"utilization": 25}},
            ("claude-code", "profile"): {
                "organization": {"rate_limit_tier": "default_claude_max"}
            },
            ("openai-codex", "models"): {
                "models": [
                    {
                        "slug": "renewed-model",
                        "visibility": "list",
                        "supported_in_api": True,
                    }
                ]
            },
            ("openai-codex", "usage"): {
                "plan_type": "plus",
                "rate_limit": {"primary_window": {"used_percent": 25}},
            },
        }[provider, endpoint]
        return httpx.Response(200, json=payload, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    credentials = ClaudeCodeCredentialResolver()
    if refused_endpoint == "models":
        request = ProviderModelListRequest(provider=provider)
        discovered = (
            list_claude_code_models(
                host_configured_egress, request, credentials=credentials
            )
            if provider == "claude-code"
            else list_codex_models(host_configured_egress, request)
        )
        assert discovered.source is ModelListSource.DYNAMIC
        assert [model.model_name for model in discovered.models] == ["renewed-model"]
    else:
        usage_request = ProviderAccountUsageRequest(provider=provider)
        usage = (
            fetch_claude_code_account_usage(
                host_configured_egress, usage_request, credentials=credentials
            )
            if provider == "claude-code"
            else fetch_codex_account_usage(host_configured_egress, usage_request)
        )
        assert usage.snapshot is not None
        assert usage.snapshot.windows[0].used_percent == 25
        assert usage.snapshot.plan == (
            "Claude Max" if provider == "claude-code" else "Plus"
        )

    attempts = [
        request
        for request in requests
        if request.url.path.endswith(f"/{refused_endpoint}")
    ]
    assert [request.headers["Authorization"] for request in attempts] == [
        "Bearer original-token",
        "Bearer renewed-token",
    ]
    assert attempts[0].url == attempts[1].url
    if provider == "openai-codex":
        assert [request.headers["ChatGPT-Account-Id"] for request in attempts] == [
            "original-account",
            "renewed-account",
        ]
