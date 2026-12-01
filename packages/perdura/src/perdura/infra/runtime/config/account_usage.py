from __future__ import annotations

import hashlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import anyio
from anyio import to_thread
from perdura.abi.plugin.provider import (
    AccountUsageAccessMode,
    AccountUsageErrorCode,
    AccountUsageFetchResult,
    AccountUsageSnapshot,
    AccountUsageWindow,
    ProviderAccountUsageRequest,
    ProviderCatalog,
)
from perdura.infra.temporal import render_compact_timestamp
from pydantic import BaseModel, ConfigDict


class AccountUsageSettingsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    model_name: str | None = None
    provider: str | None = None
    base_url: str | None = None
    supported: bool = False
    access_mode: AccountUsageAccessMode = AccountUsageAccessMode.NONE
    access_ready: bool = False
    title: str = "Account usage"
    plan: str | None = None
    lines: tuple[str, ...] = ()
    # Carries `AccountUsageSnapshot.windows` forward unflattened, alongside
    # the prose `lines` `render_account_usage_lines` renders from the same
    # snapshot -- so a caller that needs the real numbers does not have to
    # parse them back out of that prose.
    windows: tuple[AccountUsageWindow, ...] = ()
    error: str | None = None
    error_code: AccountUsageErrorCode | None = None
    fetched_at: float | None = None


def _utc_now() -> float:
    return datetime.now(UTC).timestamp()


def _format_reset(value: float | None) -> str:
    if value is None:
        return "unknown"
    total_seconds = int(value - _utc_now())
    rendered_time = render_compact_timestamp(
        value,
        timezone_name=None,
    )
    if total_seconds <= 0:
        return f"now ({rendered_time})"
    hours, remainder = divmod(total_seconds, 3600)
    minutes = remainder // 60
    if hours >= 24:
        days, next_hours = divmod(hours, 24)
        relative = f"in {days}d {next_hours}h"
    elif hours > 0:
        relative = f"in {hours}h {minutes}m"
    else:
        relative = f"in {minutes}m"
    return f"{relative} ({rendered_time})"


def render_account_usage_lines(
    snapshot: AccountUsageSnapshot | None,
    *,
    markdown: bool = False,
) -> list[str]:
    if snapshot is None:
        return []
    emphasis = "**" if markdown else ""
    lines = [f"📈 {emphasis}{snapshot.title}{emphasis}"]
    if snapshot.plan:
        lines.append(f"Provider: {snapshot.provider} ({snapshot.plan})")
    else:
        lines.append(f"Provider: {snapshot.provider}")
    for window in snapshot.windows:
        if window.used_percent is None:
            rendered = f"{window.label}: unavailable"
        else:
            remaining = max(0, round(100 - float(window.used_percent)))
            used = max(0, round(float(window.used_percent)))
            rendered = f"{window.label}: {remaining}% remaining ({used}% used)"
        if window.reset_at is not None:
            rendered = f"{rendered} • resets {_format_reset(window.reset_at)}"
        elif window.detail:
            rendered = f"{rendered} • {window.detail}"
        lines.append(rendered)
    lines.extend(snapshot.details)
    if snapshot.unavailable_reason:
        lines.append(f"Unavailable: {snapshot.unavailable_reason}")
    return lines


async def fetch_account_usage(
    provider: str | None,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    auth_file: str | None = None,
    plugin_registry: ProviderCatalog,
) -> AccountUsageSnapshot | None:
    result = await fetch_account_usage_result(
        provider,
        base_url=base_url,
        api_key=api_key,
        auth_file=auth_file,
        plugin_registry=plugin_registry,
    )
    return result.snapshot


async def fetch_account_usage_result(
    provider: str | None,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    auth_file: str | None = None,
    plugin_registry: ProviderCatalog,
) -> AccountUsageFetchResult:
    normalized_provider = provider.strip().lower() if isinstance(provider, str) else ""
    if normalized_provider in {"", "auto"}:
        return AccountUsageFetchResult()
    capability = plugin_registry.resolve_provider_capability(normalized_provider)
    if capability is None or capability.account_usage_fetcher is None:
        return AccountUsageFetchResult()
    request = ProviderAccountUsageRequest(
        provider=normalized_provider,
        base_url=base_url,
        api_key=api_key,
        auth_file=auth_file,
    )
    raw_result = await to_thread.run_sync(
        capability.account_usage_fetcher,
        request,
        abandon_on_cancel=False,
    )
    return AccountUsageFetchResult.model_validate(raw_result.model_dump(mode="python"))


# A provider's usage endpoint is shared with the person's own client, so the
# Host reads it rarely: a good read is reused for this long, and a failed read
# waits longer each time it fails again.
USAGE_REFRESH_SECONDS = 300.0
_RATE_LIMIT_BACKOFF_FLOOR_SECONDS = 300.0
_RATE_LIMIT_BACKOFF_CEILING_SECONDS = 3600.0
_FAILURE_BACKOFF_FLOOR_SECONDS = 60.0
_FAILURE_BACKOFF_CEILING_SECONDS = 900.0


def account_usage_cache_key(
    provider: str,
    *,
    base_url: str | None,
    api_key: str | None,
    auth_file: str | None,
) -> str:
    """What one usage read is about, without keeping a secret in memory twice."""
    key_digest = hashlib.sha256((api_key or "").encode()).hexdigest()
    return "\x1f".join((provider, base_url or "", auth_file or "", key_digest))


@dataclass
class _UsageEntry:
    last_good: AccountUsageSnapshot | None = None
    last_failure: AccountUsageFetchResult | None = None
    failures: int = 0
    next_attempt_at: float = 0.0

    def result(self) -> AccountUsageFetchResult:
        failure = self.last_failure
        return AccountUsageFetchResult(
            snapshot=self.last_good,
            error=None if failure is None else failure.error,
            error_code=None if failure is None else failure.error_code,
        )


@dataclass
class AccountUsageGovernor:
    """Spaces the Host's reads of a provider usage endpoint.

    Every Dashboard read of the backend section asks for usage, so without this
    one open page would call the provider on each focus and refetch. The last
    good snapshot is kept and returned, with the failure beside it, while a
    refused read waits out its backoff.
    """

    clock: Callable[[], float] = time.monotonic
    _entries: dict[str, _UsageEntry] = field(default_factory=dict)
    _lock: anyio.Lock = field(default_factory=anyio.Lock)

    async def read(
        self,
        key: str,
        fetch: Callable[[], Awaitable[AccountUsageFetchResult]],
    ) -> AccountUsageFetchResult:
        async with self._lock:
            entry = self._entries.setdefault(key, _UsageEntry())
            if self.clock() < entry.next_attempt_at:
                return entry.result()
            result = await fetch()
            now = self.clock()
            if result.snapshot is not None and result.error is None:
                entry.last_good = result.snapshot
                entry.last_failure = None
                entry.failures = 0
                entry.next_attempt_at = now + USAGE_REFRESH_SECONDS
            else:
                entry.failures += 1
                entry.last_failure = result
                entry.next_attempt_at = now + _backoff_seconds(result, entry.failures)
            return entry.result()


def _backoff_seconds(result: AccountUsageFetchResult, failures: int) -> float:
    exponent = min(failures - 1, 6)
    if result.error_code is AccountUsageErrorCode.RATE_LIMITED:
        ladder = min(
            _RATE_LIMIT_BACKOFF_FLOOR_SECONDS * 2**exponent,
            _RATE_LIMIT_BACKOFF_CEILING_SECONDS,
        )
        return max(ladder, result.retry_after_seconds or 0.0)
    return min(
        _FAILURE_BACKOFF_FLOOR_SECONDS * 2**exponent, _FAILURE_BACKOFF_CEILING_SECONDS
    )


__all__ = [
    "USAGE_REFRESH_SECONDS",
    "AccountUsageAccessMode",
    "AccountUsageErrorCode",
    "AccountUsageFetchResult",
    "AccountUsageGovernor",
    "AccountUsageSettingsView",
    "AccountUsageSnapshot",
    "AccountUsageWindow",
    "account_usage_cache_key",
    "fetch_account_usage",
    "fetch_account_usage_result",
    "render_account_usage_lines",
]
