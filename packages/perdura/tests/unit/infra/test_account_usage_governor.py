"""The Host reads a provider's usage endpoint rarely and says a refusal calmly."""

from __future__ import annotations

import httpx
import pytest
from perdura.abi.plugin.provider import (
    AccountUsageErrorCode,
    AccountUsageFetchResult,
    AccountUsageSnapshot,
    AccountUsageWindow,
    ProviderAccountUsageRequest,
)
from perdura.infra.runtime.config.account_usage import (
    USAGE_REFRESH_SECONDS,
    AccountUsageGovernor,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.claude_code_provider import account_usage
from perdura.plugins.builtin.claude_code_provider.credentials import (
    ClaudeCodeCredentialResolver,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _good(percent: float) -> AccountUsageFetchResult:
    return AccountUsageFetchResult(
        snapshot=AccountUsageSnapshot(
            provider="claude-code",
            source="usage_api",
            fetched_at=1.0,
            windows=(AccountUsageWindow(label="Session", used_percent=percent),),
        )
    )


def _rate_limited(retry_after: float | None = None) -> AccountUsageFetchResult:
    return AccountUsageFetchResult(
        error="limited",
        error_code=AccountUsageErrorCode.RATE_LIMITED,
        retry_after_seconds=retry_after,
    )


class _Provider:
    def __init__(self, *results: AccountUsageFetchResult) -> None:
        self.results = list(results)
        self.calls = 0

    async def __call__(self) -> AccountUsageFetchResult:
        self.calls += 1
        return self.results.pop(0)


async def test_a_good_read_is_reused_until_the_refresh_period_passes() -> None:
    clock = _Clock()
    governor = AccountUsageGovernor(clock=clock)
    provider = _Provider(_good(10), _good(20))

    first = await governor.read("k", provider)
    again = await governor.read("k", provider)
    assert provider.calls == 1
    assert again == first

    clock.now += USAGE_REFRESH_SECONDS + 1
    refreshed = await governor.read("k", provider)
    assert provider.calls == 2
    assert refreshed.snapshot is not None
    assert refreshed.snapshot.windows[0].used_percent == 20


async def test_a_refusal_makes_no_immediate_request_and_keeps_the_last_good_read() -> (
    None
):
    clock = _Clock()
    governor = AccountUsageGovernor(clock=clock)
    provider = _Provider(_good(10), _rate_limited(), _good(30))
    await governor.read("k", provider)
    clock.now += USAGE_REFRESH_SECONDS + 1

    refused = await governor.read("k", provider)
    assert provider.calls == 2
    assert refused.error_code is AccountUsageErrorCode.RATE_LIMITED
    assert refused.snapshot is not None
    assert refused.snapshot.windows[0].used_percent == 10

    for _ in range(5):
        clock.now += 30
        held = await governor.read("k", provider)
        assert held == refused
    assert provider.calls == 2

    clock.now += 3600
    recovered = await governor.read("k", provider)
    assert provider.calls == 3
    assert recovered.error is None
    assert recovered.snapshot is not None
    assert recovered.snapshot.windows[0].used_percent == 30


@pytest.mark.parametrize("retry_after", [None, 7200.0])
async def test_repeated_refusals_wait_longer_and_honour_the_provider_wait(
    retry_after: float | None,
) -> None:
    clock = _Clock()
    governor = AccountUsageGovernor(clock=clock)
    provider = _Provider(_rate_limited(retry_after), _rate_limited(retry_after))
    await governor.read("k", provider)

    clock.now += 200
    await governor.read("k", provider)
    assert provider.calls == 1, "a refusal waits several minutes at the least"

    clock.now += 7300 if retry_after else 400
    await governor.read("k", provider)
    assert provider.calls == 2


def test_a_rate_limit_reaches_the_result_as_a_code_and_never_as_the_raw_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(429, headers={"retry-after": "900"})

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
    assert result.error_code is AccountUsageErrorCode.RATE_LIMITED
    assert result.retry_after_seconds == 900.0
    assert result.error is not None
    assert "429" not in result.error
    assert "http" not in result.error.lower()
    assert len(requests) == 1
