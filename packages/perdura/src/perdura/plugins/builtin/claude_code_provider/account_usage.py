"""Claude Code subscription account usage read through the Anthropic OAuth API."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import httpx
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.provider import (
    CREDENTIAL_REJECTED_STATUS_CODES,
    AccountUsageFetchResult,
    AccountUsageSnapshot,
    AccountUsageWindow,
    ProviderAccountUsageRequest,
    format_usage_plan_label,
    parse_usage_number,
    parse_usage_timestamp,
)
from perdura.plugins.account_usage_failure import account_usage_failure
from perdura.plugins.builtin.claude_code_provider.credentials import (
    ANTHROPIC_API_VERSION,
    ANTHROPIC_OAUTH_BETA,
    ClaudeCodeCredentialResolver,
    claude_code_fingerprint_headers,
)
from perdura.plugins.network_httpx import (
    host_configured_blocking_client,
)
from perdura.plugins.provider_http import (
    get_with_reloaded_credentials,
    read_replacement_credentials,
)

ANTHROPIC_OAUTH_BASE_URL = "https://api.anthropic.com"

# The payload also carries codename windows (`tangelo`, `iguana_necktie`, ...)
# that are unannounced and unstable. Only the named windows below are read, so a
# codename appearing or vanishing never changes what this reports.
_WINDOW_LABELS: tuple[tuple[str, str], ...] = (
    ("five_hour", "Session"),
    ("seven_day", "Weekly"),
    ("seven_day_opus", "Weekly (Opus)"),
    ("seven_day_sonnet", "Weekly (Sonnet)"),
)

# Anthropic prefixes the default tier of every plan; it names the default, not
# the plan, and reads as noise in "Default Claude Max 20x".
_TIER_DEFAULT_PREFIX = "default_"


def _utc_now() -> float:
    return datetime.now(UTC).timestamp()


def _resolve_usage_base_url(base_url: str | None) -> str:
    """The OAuth API root, from a model's configured base URL or the default.

    A model's `api_base` addresses the Messages API and so ends in `/v1`, which
    the OAuth endpoints sit beside rather than under.
    """
    normalized = (base_url or "").strip().rstrip("/")
    if not normalized:
        return ANTHROPIC_OAUTH_BASE_URL
    return normalized.removesuffix("/v1")


def _oauth_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "anthropic-version": ANTHROPIC_API_VERSION,
        "anthropic-beta": ANTHROPIC_OAUTH_BETA,
        **claude_code_fingerprint_headers(),
    }


def _read_windows(payload: dict[str, object]) -> tuple[AccountUsageWindow, ...]:
    windows: list[AccountUsageWindow] = []
    for key, label in _WINDOW_LABELS:
        raw_window = payload.get(key)
        if not isinstance(raw_window, dict):
            continue
        used_percent = parse_usage_number(raw_window.get("utilization"))
        if used_percent is None:
            continue
        windows.append(
            AccountUsageWindow(
                label=label,
                used_percent=used_percent,
                reset_at=parse_usage_timestamp(raw_window.get("resets_at")),
            )
        )
    return tuple(windows)


def _read_extra_usage_details(payload: dict[str, object]) -> tuple[str, ...]:
    extra_usage = payload.get("extra_usage")
    if not isinstance(extra_usage, dict):
        return ()
    if extra_usage.get("is_enabled") is not True:
        return ()
    used_credits = parse_usage_number(extra_usage.get("used_credits"))
    monthly_limit = parse_usage_number(extra_usage.get("monthly_limit"))
    if used_credits is not None and monthly_limit is not None:
        return (f"Extra usage: ${used_credits:.2f} of ${monthly_limit:.2f} used",)
    utilization = parse_usage_number(extra_usage.get("utilization"))
    if utilization is None:
        return ()
    return (f"Extra usage: {utilization:.0f}% used",)


def _read_plan_label(
    send: Callable[[str], httpx.Response],
    token: str,
    replacement: Callable[[str], str | None],
) -> str | None:
    """The subscription tier, or None when the profile endpoint does not answer.

    The plan is a label on limits that were already read; losing it must not
    lose them, so a profile failure is not the snapshot's failure.
    """
    try:
        response, _ = get_with_reloaded_credentials(send, token, replacement)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    organization = payload.get("organization")
    if not isinstance(organization, dict):
        return None
    tier = organization.get("rate_limit_tier")
    if not isinstance(tier, str):
        return None
    return format_usage_plan_label(tier.removeprefix(_TIER_DEFAULT_PREFIX))


def fetch_claude_code_account_usage(
    egress: HostConfiguredEgressFactory,
    request: ProviderAccountUsageRequest,
    *,
    credentials: ClaudeCodeCredentialResolver,
) -> AccountUsageFetchResult:
    try:
        auth_file = Path(request.auth_file).expanduser() if request.auth_file else None
        resolve = partial(credentials.resolve_access_token, auth_file)
        token = resolve()
        if token is None:
            raise RuntimeError(
                "Claude Code account usage needs a subscription login: no OAuth "
                "token in the environment or the local Claude CLI login state. "
                "Run `claude login`, then retry."
            )
        base_url = _resolve_usage_base_url(request.base_url)
        with host_configured_blocking_client(
            egress, base_url, headers=_oauth_headers(token)
        ) as client:

            def send(path: str, access_token: str) -> httpx.Response:
                response = client.get(
                    f"{base_url}/api/oauth/{path}",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                if response.status_code in CREDENTIAL_REJECTED_STATUS_CODES:
                    credentials.invalidate(access_token)
                return response

            def replacement(rejected: str) -> str | None:
                return read_replacement_credentials(
                    resolve, rejected, access_token=lambda value: value
                )

            response, token = get_with_reloaded_credentials(
                partial(send, "usage"), token, replacement
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise RuntimeError(
                    "Claude Code usage response must be a JSON object: "
                    f"url={base_url}/api/oauth/usage type={type(payload).__name__}"
                )
            plan = _read_plan_label(partial(send, "profile"), token, replacement)
        return AccountUsageFetchResult(
            snapshot=AccountUsageSnapshot(
                provider=request.provider,
                source="usage_api",
                fetched_at=_utc_now(),
                plan=plan,
                windows=_read_windows(payload),
                details=_read_extra_usage_details(payload),
            )
        )
    except Exception as exc:
        return account_usage_failure(request.provider, exc)


__all__ = ["ANTHROPIC_OAUTH_BASE_URL", "fetch_claude_code_account_usage"]
