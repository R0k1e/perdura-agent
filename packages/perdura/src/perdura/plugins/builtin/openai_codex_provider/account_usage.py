from __future__ import annotations

from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import httpx
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.provider import (
    AccountUsageFetchResult,
    AccountUsageSnapshot,
    AccountUsageWindow,
    ProviderAccountUsageRequest,
    format_usage_plan_label,
    parse_usage_number,
    parse_usage_timestamp,
)
from perdura.plugins.account_usage_failure import account_usage_failure
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    OPENAI_CODEX_RESPONSES_BASE_URL,
    CodexCredentials,
    default_codex_auth_file,
    read_replacement_codex_credentials,
    resolve_codex_credentials,
)
from perdura.plugins.network_httpx import (
    host_configured_blocking_client,
)
from perdura.plugins.provider_http import get_with_reloaded_credentials


def _utc_now() -> float:
    return datetime.now(UTC).timestamp()


def _resolve_codex_usage_url(base_url: str | None) -> str:
    normalized = (base_url or "").strip().rstrip("/")
    if not normalized:
        normalized = OPENAI_CODEX_RESPONSES_BASE_URL
    if normalized.endswith("/codex"):
        normalized = normalized[: -len("/codex")]
    if "/backend-api" in normalized:
        return f"{normalized}/wham/usage"
    return f"{normalized}/api/codex/usage"


def fetch_codex_account_usage(
    egress: HostConfiguredEgressFactory,
    request: ProviderAccountUsageRequest,
) -> AccountUsageFetchResult:
    try:
        auth_file = (
            Path(request.auth_file).expanduser()
            if request.auth_file
            else default_codex_auth_file()
        )
        resolve = partial(resolve_codex_credentials, auth_file)
        credentials = resolve()
        access_token = credentials.access_token
        if access_token is None:
            raise RuntimeError("Codex subscription token is not available")
        base_url = OPENAI_CODEX_RESPONSES_BASE_URL
        headers = {
            "Accept": "application/json",
            "User-Agent": "Perdura",
        }
        usage_url = _resolve_codex_usage_url(request.base_url or base_url)
        with host_configured_blocking_client(
            egress, usage_url, headers=headers
        ) as client:

            def send(login: CodexCredentials) -> httpx.Response:
                auth = {"Authorization": f"Bearer {login.access_token}"}
                if login.account_id:
                    auth["ChatGPT-Account-Id"] = login.account_id
                return client.get(usage_url, headers=auth)

            response, _ = get_with_reloaded_credentials(
                send,
                credentials,
                lambda _: read_replacement_codex_credentials(resolve, access_token),
            )
            response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Codex usage response must be a JSON object")
        rate_limit = payload.get("rate_limit")
        rate_limit_map = (
            {str(key): value for key, value in rate_limit.items()}
            if isinstance(rate_limit, dict)
            else {}
        )
        windows: list[AccountUsageWindow] = []
        for key, label in (
            ("primary_window", "Session"),
            ("secondary_window", "Weekly"),
        ):
            raw_window = rate_limit_map.get(key)
            if not isinstance(raw_window, dict):
                continue
            used_percent = parse_usage_number(raw_window.get("used_percent"))
            if used_percent is None:
                continue
            windows.append(
                AccountUsageWindow(
                    label=label,
                    used_percent=used_percent,
                    reset_at=parse_usage_timestamp(raw_window.get("reset_at")),
                )
            )
        details: list[str] = []
        credits = payload.get("credits")
        credits_map = (
            {str(key): value for key, value in credits.items()}
            if isinstance(credits, dict)
            else {}
        )
        if credits_map.get("has_credits") is True:
            balance = parse_usage_number(credits_map.get("balance"))
            if balance is not None:
                details.append(f"Credits balance: ${balance:.2f}")
            elif credits_map.get("unlimited") is True:
                details.append("Credits balance: unlimited")
        return AccountUsageFetchResult(
            snapshot=AccountUsageSnapshot(
                provider=request.provider,
                source="usage_api",
                fetched_at=_utc_now(),
                plan=format_usage_plan_label(payload.get("plan_type")),
                windows=tuple(windows),
                details=tuple(details),
            )
        )
    except Exception as exc:
        return account_usage_failure(request.provider, exc)


__all__ = ["fetch_codex_account_usage"]
