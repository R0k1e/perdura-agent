from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from perdura.abi.plugin.provider import (
    AccountUsageAccessMode,
    ProviderCapability,
    WireProtocol,
)
from perdura.infra.runtime.config.account_usage import (
    AccountUsageFetchResult,
    AccountUsageSnapshot,
    AccountUsageWindow,
    fetch_account_usage,
    fetch_account_usage_result,
    render_account_usage_lines,
)


def test_render_account_usage_lines_includes_reset_and_provider() -> None:
    snapshot = AccountUsageSnapshot(
        provider="openai-codex",
        source="usage_api",
        fetched_at=datetime.now(UTC).timestamp(),
        plan="Pro",
        windows=(
            AccountUsageWindow(
                label="Session",
                used_percent=25.0,
                reset_at=datetime.now(UTC).timestamp(),
            ),
        ),
        details=("Credits balance: $9.99",),
    )

    lines = render_account_usage_lines(snapshot)

    assert lines[0] == "📈 Account limits"
    assert "openai-codex (Pro)" in lines[1]
    assert "Session: 75% remaining (25% used)" in lines[2]
    assert "Credits balance: $9.99" in lines[3]


async def test_fetch_account_usage_result_surfaces_fetch_errors(monkeypatch) -> None:
    plugin_registry = SimpleNamespace(
        resolve_provider_capability=lambda provider: ProviderCapability(
            provider_name=provider,
            wire_protocol=WireProtocol.OPENAI_RESPONSES,
            account_usage_access_mode=AccountUsageAccessMode.LOCAL_SUBSCRIPTION,
            account_usage_fetcher=lambda request: AccountUsageFetchResult(
                error="usage timeout"
            ),
        )
    )

    result = await fetch_account_usage_result(
        "openai-codex",
        plugin_registry=plugin_registry,
    )

    assert result == AccountUsageFetchResult(error="usage timeout")
    assert (
        await fetch_account_usage("openai-codex", plugin_registry=plugin_registry)
        is None
    )


async def test_fetch_account_usage_result_does_not_block_custom_provider_capability(
    monkeypatch,
) -> None:
    plugin_registry = SimpleNamespace(
        resolve_provider_capability=lambda provider: ProviderCapability(
            provider_name=provider,
            wire_protocol=WireProtocol.OPENAI_RESPONSES,
            account_usage_access_mode=AccountUsageAccessMode.LOCAL_SUBSCRIPTION,
            account_usage_fetcher=lambda request: AccountUsageFetchResult(
                snapshot=AccountUsageSnapshot(
                    provider=request.provider,
                    source="usage_api",
                    fetched_at=1_900_000_000.0,
                    title="Custom limits",
                )
            ),
        )
    )

    result = await fetch_account_usage_result("custom", plugin_registry=plugin_registry)

    assert result.snapshot is not None
    assert result.snapshot.provider == "custom"
